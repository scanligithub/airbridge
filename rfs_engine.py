# rfs_engine.py
# -*- coding: utf-8 -*-
"""Host-local, root-scoped RFS with Windows handle-based path validation.

The legacy FSEngine remains intentionally separate. This module accepts only
root_id + relative_path and never accepts an Agent-supplied absolute path.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import math
import ntpath
import os
import re
import stat as stat_module
import sys
import threading
import time
import uuid
import hmac
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple


MAX_RFS_IO_BYTES = 40 * 1024
MAX_RFS_RESULT_BYTES = 58 * 1024
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 1000
ROOTS_REGISTRY_KEY = r"SOFTWARE\AirBridge\RFS"
ROOTS_REGISTRY_VALUE = "RootsJson"

RFS_OPERATIONS = frozenset({
    "stat", "list", "read", "write", "mkdir", "move", "delete",
})
ROOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED_WINDOWS_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
    *(f"COM{digit}" for digit in ("¹", "²", "³")),
    *(f"LPT{digit}" for digit in ("¹", "²", "³")),
})


class RFSException(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_error(self) -> Dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class RootConfig:
    root_id: str
    path: str
    enabled: bool
    allowed_ops: Tuple[str, ...]
    max_read_bytes: int = MAX_RFS_IO_BYTES
    max_write_bytes: int = MAX_RFS_IO_BYTES

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "RootConfig":
        if not isinstance(value, Mapping):
            raise RFSException("ROOT_REGISTRY_INVALID", "each root entry must be an object")
        root_id = value.get("root_id")
        if not isinstance(root_id, str) or not ROOT_ID_RE.fullmatch(root_id):
            raise RFSException("ROOT_REGISTRY_INVALID", "root_id has an invalid format")
        path = value.get("path")
        if not isinstance(path, str) or not path.strip():
            raise RFSException("ROOT_REGISTRY_INVALID", f"root {root_id!r} has no path")
        supplied_path = path.strip()
        drive, raw_tail = ntpath.splitdrive(supplied_path)
        raw_parts = [part for part in raw_tail.replace("/", "\\").split("\\") if part]
        if any(part in (".", "..") for part in raw_parts):
            raise RFSException("ROOT_PATH_INVALID", "registered root path cannot contain dot or parent traversal")
        for part in raw_parts:
            if part.endswith((".", " ")):
                raise RFSException("ROOT_PATH_INVALID", "registered root path contains a trailing dot or space")
            if any(ch in '<>:"|?*' for ch in part):
                raise RFSException("ROOT_PATH_INVALID", "registered root path contains an invalid Windows character")
            if len(part.encode("utf-16-le")) // 2 > 255:
                raise RFSException("ROOT_PATH_INVALID", "registered root path component exceeds 255 UTF-16 units")
            if part.split(".", 1)[0].rstrip(" .").upper() in RESERVED_WINDOWS_NAMES:
                raise RFSException("ROOT_PATH_INVALID", "registered root path contains a reserved Windows name")
        path = ntpath.normpath(supplied_path)
        if len(path.encode("utf-16-le")) // 2 > 32750:
            raise RFSException("ROOT_PATH_INVALID", "registered root path exceeds the Win32 path limit")
        drive, tail = ntpath.splitdrive(path)
        if (
            not ntpath.isabs(path)
            or not re.fullmatch(r"[A-Za-z]:", drive)
            or path.startswith(("\\\\", "\\?\\", "\\.\\"))
            or any(ord(ch) < 32 for ch in path)
        ):
            raise RFSException(
                "ROOT_PATH_INVALID",
                "registered roots must be absolute local drive paths (UNC/device paths are denied)",
            )
        if tail in ("", "\\"):
            raise RFSException("ROOT_PATH_INVALID", "a volume root cannot be registered as an RFS root")
        if any(part in ("", ".", "..") for part in tail.split("\\")[1:]):
            raise RFSException("ROOT_PATH_INVALID", "registered root path is not canonical")
        enabled = value.get("enabled", True)
        if not isinstance(enabled, bool):
            raise RFSException("ROOT_REGISTRY_INVALID", "enabled must be a boolean")
        allowed = value.get("allowed_ops", [])
        if not isinstance(allowed, list) or any(
            not isinstance(item, str) or item not in RFS_OPERATIONS for item in allowed
        ):
            raise RFSException("ROOT_REGISTRY_INVALID", "allowed_ops contains an unknown operation")
        read_limit = value.get("max_read_bytes", MAX_RFS_IO_BYTES)
        write_limit = value.get("max_write_bytes", MAX_RFS_IO_BYTES)
        for name, limit in (("max_read_bytes", read_limit), ("max_write_bytes", write_limit)):
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RFS_IO_BYTES:
                raise RFSException(
                    "ROOT_REGISTRY_INVALID",
                    f"{name} must be between 1 and {MAX_RFS_IO_BYTES}",
                )
        return cls(
            root_id=root_id,
            path=path,
            enabled=enabled,
            allowed_ops=tuple(sorted(set(allowed))),
            max_read_bytes=read_limit,
            max_write_bytes=write_limit,
        )


class RootRegistry:
    """Read-only view of the locally administered HKLM Root Registry."""

    def __init__(self, roots: Iterable[Mapping[str, Any]] = ()):
        parsed: Dict[str, RootConfig] = {}
        for raw in roots:
            root = RootConfig.from_mapping(raw)
            if root.root_id in parsed:
                raise RFSException(
                    "ROOT_REGISTRY_INVALID", f"duplicate root_id: {root.root_id}"
                )
            parsed[root.root_id] = root
        self._roots = parsed

    @classmethod
    def from_machine_registry(cls) -> "RootRegistry":
        if os.name != "nt":
            raise RFSException(
                "ROOT_REGISTRY_UNAVAILABLE",
                "the machine Root Registry is available only on Windows",
            )
        try:
            import winreg
            access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, ROOTS_REGISTRY_KEY, 0, access
            ) as key:
                raw, value_type = winreg.QueryValueEx(key, ROOTS_REGISTRY_VALUE)
            if value_type != winreg.REG_SZ or not isinstance(raw, str):
                raise RFSException(
                    "ROOT_REGISTRY_INVALID", "RootsJson must be an HKLM REG_SZ value"
                )
            document = json.loads(raw)
            if (
                not isinstance(document, dict)
                or isinstance(document.get("version"), bool)
                or document.get("version") != 1
            ):
                raise RFSException(
                    "ROOT_REGISTRY_INVALID", "Root Registry JSON version must be 1"
                )
            roots = document.get("roots")
            if not isinstance(roots, list):
                raise RFSException(
                    "ROOT_REGISTRY_INVALID", "Root Registry JSON must contain a roots array"
                )
            return cls(roots)
        except RFSException:
            raise
        except Exception as exc:
            raise RFSException(
                "ROOT_REGISTRY_UNAVAILABLE",
                f"cannot read HKLM\\{ROOTS_REGISTRY_KEY}\\{ROOTS_REGISTRY_VALUE}: {exc}",
            ) from exc

    def list_roots(self) -> List[Dict[str, Any]]:
        return [
            {
                "root_id": root.root_id,
                "enabled": root.enabled,
                "allowed_ops": list(root.allowed_ops),
                "max_read_bytes": root.max_read_bytes,
                "max_write_bytes": root.max_write_bytes,
            }
            for root in sorted(self._roots.values(), key=lambda item: item.root_id)
            if root.enabled
        ]

    def get(self, root_id: Any) -> RootConfig:
        if not isinstance(root_id, str) or not root_id:
            raise RFSException("ROOT_ID_REQUIRED", "root_id is required")
        root = self._roots.get(root_id)
        if root is None or not root.enabled:
            raise RFSException("ROOT_NOT_FOUND", "root_id is unknown or disabled")
        return root


def validate_relative_path(value: Any, allow_root: bool = True) -> Tuple[str, ...]:
    """Validate API paths before any host path is constructed."""
    if not isinstance(value, str):
        raise RFSException("INVALID_PATH", "relative_path must be a string")
    if value == "":
        if allow_root:
            return ()
        raise RFSException("INVALID_PATH", "the root itself cannot be modified")
    if (
        value.startswith(("/", "\\\\"))
        or "\\" in value
        or any(ch in '<>"|?*' for ch in value)
        or ":" in value
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise RFSException(
            "INVALID_PATH",
            "absolute paths, backslashes, drive/ADS syntax, and control characters are denied",
        )
    parts = value.split("/")
    if any(part.startswith(".__airbridge_rfs_") for part in parts):
        raise RFSException("INVALID_PATH", "reserved AirBridge temporary path prefix")
    if len(parts) > 128:
        raise RFSException("INVALID_PATH", "relative_path exceeds 128 path components")
    if any(part in ("", ".", "..") for part in parts):
        raise RFSException("INVALID_PATH", "empty, dot, and parent path segments are denied")
    for part in parts:
        if part.endswith((".", " ")):
            raise RFSException("INVALID_PATH", "trailing dots and spaces are denied")
        if len(part.encode("utf-16-le")) // 2 > 255:
            raise RFSException("INVALID_PATH", "path component exceeds 255 UTF-16 units")
        stem = part.split(".", 1)[0].rstrip(" .").upper()
        if stem in RESERVED_WINDOWS_NAMES:
            raise RFSException("INVALID_PATH", f"reserved Windows device name: {part}")
        if len(part) > 255:
            raise RFSException("INVALID_PATH", "path component exceeds 255 characters")
    if len(value) > 1024 or len(value.encode("utf-16-le")) // 2 > 1024:
        raise RFSException("INVALID_PATH", "relative_path exceeds the 1024-character contract limit")
    return tuple(parts)


if os.name == "nt":
    import msvcrt
    from ctypes import wintypes

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    DELETE_ACCESS = 0x00010000
    READ_CONTROL = 0x00020000
    WRITE_DAC = 0x00040000
    FILE_READ_ATTRIBUTES = 0x00000080
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    CREATE_NEW = 1
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    FILE_ADD_FILE = 0x00000002
    FILE_ADD_SUBDIRECTORY = 0x00000004
    DRIVE_FIXED = 3
    FILE_RENAME_INFO_CLASS = 3
    FILE_DISPOSITION_INFO_CLASS = 4
    FILE_BEGIN = 0
    FILE_END = 2

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FILETIME),
            ("ftLastAccessTime", _FILETIME),
            ("ftLastWriteTime", _FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _FILE_RENAME_INFO_HEAD(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", wintypes.BOOLEAN),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
        ]

    class _FILE_DISPOSITION_INFO(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _KERNEL32.CreateFileW.restype = wintypes.HANDLE
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL
    _KERNEL32.GetCurrentProcess.restype = wintypes.HANDLE
    _KERNEL32.DuplicateHandle.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    _KERNEL32.DuplicateHandle.restype = wintypes.BOOL
    _KERNEL32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)
    ]
    _KERNEL32.GetFileInformationByHandle.restype = wintypes.BOOL
    _KERNEL32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD
    ]
    _KERNEL32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _KERNEL32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _KERNEL32.GetDriveTypeW.restype = wintypes.UINT
    _KERNEL32.GetWindowsDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    _KERNEL32.GetWindowsDirectoryW.restype = wintypes.UINT
    _KERNEL32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    _KERNEL32.GetSystemDirectoryW.restype = wintypes.UINT
    _KERNEL32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, wintypes.LPVOID]
    _KERNEL32.CreateDirectoryW.restype = wintypes.BOOL
    _KERNEL32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, wintypes.INT, wintypes.LPVOID, wintypes.DWORD
    ]
    _KERNEL32.SetFileInformationByHandle.restype = wintypes.BOOL
    _KERNEL32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD
    ]
    _KERNEL32.SetFilePointerEx.restype = wintypes.BOOL
    _KERNEL32.SetEndOfFile.argtypes = [wintypes.HANDLE]
    _KERNEL32.SetEndOfFile.restype = wintypes.BOOL
    _KERNEL32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _KERNEL32.FlushFileBuffers.restype = wintypes.BOOL
    _KERNEL32.LocalFree.argtypes = [ctypes.c_void_p]
    _KERNEL32.LocalFree.restype = ctypes.c_void_p

    _ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _ADVAPI32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _ADVAPI32.GetSecurityInfo.restype = wintypes.DWORD
    _ADVAPI32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    _ADVAPI32.SetSecurityInfo.restype = wintypes.DWORD
    _ADVAPI32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    ]
    _ADVAPI32.GetSecurityDescriptorControl.restype = wintypes.BOOL


class _WindowsPathAccess:
    """Windows path access that holds validated directory handles open.

    Every component is opened with OPEN_REPARSE_POINT. Parent handles omit
    FILE_SHARE_DELETE so checked directories cannot be renamed/replaced while
    an operation is in progress. File contents are read/written through the
    exact validated HANDLE, not by reopening the checked pathname.
    """

    def __init__(
        self, root: RootConfig, forbidden_final_roots: Sequence[str] = ()
    ):
        if os.name != "nt":
            raise RFSException("PLATFORM_UNSUPPORTED", "secure RFS path access requires Windows")
        self.root = root
        self.root_path = ntpath.normpath(root.path)
        self.forbidden_final_roots = tuple(
            ntpath.normcase(ntpath.normpath(value))
            for value in forbidden_final_roots
        )

    @staticmethod
    def _native_path(path: str) -> str:
        # Internal long-path prefix: caller input still must be a canonical
        # drive-rooted path or a validated relative path.
        if path.startswith("\\\\?\\"):
            return path
        if path.startswith("\\\\"):
            return "\\\\?\\UNC\\" + path[2:]
        return "\\\\?\\" + ntpath.abspath(path)

    @staticmethod
    def _raise_last_error(action: str) -> None:
        error = ctypes.get_last_error()
        if error in (2, 3):
            code = "NOT_FOUND"
        elif error == 5:
            code = "ACCESS_DENIED"
        elif error in (80, 183):
            code = "ALREADY_EXISTS"
        elif error == 145:
            code = "DIRECTORY_NOT_EMPTY"
        elif error == 32:
            code = "PATH_IN_USE"
        else:
            code = "WINDOWS_IO_ERROR"
        raise RFSException(code, f"{action} failed (WinError {error})")

    @staticmethod
    def _open_handle(
        path: str, access: int, flags: int, creation: int = OPEN_EXISTING,
        share_mode: int = FILE_SHARE_READ | FILE_SHARE_WRITE,
    ):
        handle = _KERNEL32.CreateFileW(
            _WindowsPathAccess._native_path(path),
            access,
            share_mode,
            None,
            creation,
            flags | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE or handle is None:
            _WindowsPathAccess._raise_last_error("CreateFileW")
        return handle

    @staticmethod
    def _close(handle) -> None:
        if handle not in (None, _INVALID_HANDLE_VALUE):
            _KERNEL32.CloseHandle(handle)

    @staticmethod
    def _info(handle) -> _BY_HANDLE_FILE_INFORMATION:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _KERNEL32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            _WindowsPathAccess._raise_last_error("GetFileInformationByHandle")
        return info

    @staticmethod
    def _final_path(handle) -> str:
        buffer = ctypes.create_unicode_buffer(32768)
        length = _KERNEL32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            _WindowsPathAccess._raise_last_error("GetFinalPathNameByHandleW")
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return ntpath.normcase(ntpath.normpath(value))

    @staticmethod
    def _identity(info: _BY_HANDLE_FILE_INFORMATION) -> Tuple[int, int, int]:
        index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        return int(info.dwVolumeSerialNumber), index, int(info.dwFileAttributes)

    @staticmethod
    def _contained(root_final: str, target_final: str) -> bool:
        try:
            return ntpath.commonpath((root_final, target_final)) == root_final
        except ValueError:
            return False

    @staticmethod
    def _overlaps(first_final: str, second_final: str) -> bool:
        """Return true when either path is equal to or an ancestor of the other."""
        first = ntpath.normcase(ntpath.normpath(first_final))
        second = ntpath.normcase(ntpath.normpath(second_final))
        try:
            common = ntpath.commonpath((first, second))
        except ValueError:
            return False
        return common == first or common == second

    def _open_directory(
        self, path: str, root_final: Optional[str] = None,
        access: int = FILE_READ_ATTRIBUTES,
    ):
        handle = self._open_handle(path, access, FILE_FLAG_BACKUP_SEMANTICS)
        try:
            info = self._info(handle)
            if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                raise RFSException(
                    "REPARSE_POINT_DENIED", "reparse point directory component is denied"
                )
            if not info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
                raise RFSException("NOT_DIRECTORY", "path component is not a directory")
            final = self._final_path(handle)
            if root_final is not None and not self._contained(root_final, final):
                raise RFSException(
                    "PATH_ESCAPE_DENIED", "resolved directory is outside the registered root"
                )
            return handle, info, final
        except Exception:
            self._close(handle)
            raise

    @contextmanager
    def _root_chain(self):
        drive, tail = ntpath.splitdrive(self.root_path)
        if not re.fullmatch(r"[A-Za-z]:", drive):
            raise RFSException("ROOT_PATH_INVALID", "root must be on a local drive")
        drive_root = drive + "\\"
        if _KERNEL32.GetDriveTypeW(drive_root) != DRIVE_FIXED:
            raise RFSException("ROOT_DRIVE_DENIED", "only fixed local drives can be registered as RFS roots")
        handles = []
        try:
            current = drive_root
            handle, _, _ = self._open_directory(current)
            handles.append(handle)
            for component in [part for part in tail.split("\\") if part]:
                current = ntpath.join(current, component)
                handle, _, _ = self._open_directory(current)
                handles.append(handle)
            root_handle = handles[-1]
            root_final = self._final_path(root_handle)
            root_volume = int(self._info(root_handle).dwVolumeSerialNumber)
            final_drive, final_tail = ntpath.splitdrive(root_final)
            if (
                not ntpath.isabs(root_final)
                or not re.fullmatch(r"[A-Za-z]:", final_drive)
                or not final_tail.startswith("\\")
            ):
                raise RFSException(
                    "ROOT_PATH_INVALID",
                    "registered root did not resolve to an absolute local drive path",
                )
            # GetFinalPathNameByHandleW may canonicalize an equivalent path
            # (for example, a DOS 8.3 alias). The root handle, its final path,
            # and its volume identity define the boundary; do not compare the
            # user-administered path string byte-for-byte with that canonical form.
            for forbidden_final in self.forbidden_final_roots:
                if self._overlaps(root_final, forbidden_final):
                    raise RFSException(
                        "RESERVED_PATH_DENIED",
                        "registered root overlaps an AirBridge-reserved local directory",
                    )
            yield handles, current, root_handle, root_final, root_volume
        finally:
            for handle in reversed(handles):
                self._close(handle)

    @contextmanager
    def _parent_chain(
        self, parent_parts: Sequence[str], access: int = FILE_READ_ATTRIBUTES,
        missing_code: str = "NOT_FOUND",
    ):
        with self._root_chain() as (
            handles, root_path, root_handle, root_final, root_volume
        ):
            current = root_path
            parts = list(parent_parts)
            if not parts and access != FILE_READ_ATTRIBUTES:
                handle, _, _ = self._open_directory(
                    current, root_final=root_final, access=access
                )
                handles.append(handle)
            else:
                for index, component in enumerate(parts):
                    current = ntpath.join(current, component)
                    component_access = access if index == len(parts) - 1 else FILE_READ_ATTRIBUTES
                    try:
                        handle, _, _ = self._open_directory(
                            current, root_final=root_final, access=component_access
                        )
                    except RFSException as exc:
                        if exc.code in ("NOT_FOUND", "NOT_DIRECTORY") and missing_code != "NOT_FOUND":
                            raise RFSException(
                                missing_code, "parent directory does not exist"
                            ) from exc
                        raise
                    handles.append(handle)
            yield handles, current, handles[-1], root_final, root_volume

    @contextmanager
    def _target(self, parts: Sequence[str], access: int = FILE_READ_ATTRIBUTES):
        if not parts:
            with self._root_chain() as (handles, path, handle, root_final, root_volume):
                yield handle, self._info(handle), path, root_final, root_volume
            return
        with self._parent_chain(parts[:-1]) as (
            handles, parent_path, parent_handle, root_final, root_volume
        ):
            path = ntpath.join(parent_path, parts[-1])
            handle = self._open_handle(
                path, access, FILE_FLAG_BACKUP_SEMANTICS
            )
            try:
                info = self._info(handle)
                if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                    raise RFSException(
                        "REPARSE_POINT_DENIED", "reparse point target is denied"
                    )
                if (
                    not info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY
                    and int(info.nNumberOfLinks) > 1
                ):
                    raise RFSException(
                        "HARD_LINK_DENIED",
                        "files with multiple hard links are denied by the RFS boundary policy",
                    )
                final = self._final_path(handle)
                target_volume = int(info.dwVolumeSerialNumber)
                if target_volume != root_volume or not self._contained(root_final, final):
                    raise RFSException(
                        "PATH_ESCAPE_DENIED", "resolved target is outside the registered root"
                    )
                yield handle, info, path, root_final, root_volume
            finally:
                self._close(handle)

    @staticmethod
    def _file_object(handle, mode: str):
        # Duplicate the already-validated handle: _target owns and closes the
        # original, while the file object owns only this duplicate.
        current = _KERNEL32.GetCurrentProcess()
        duplicate = ctypes.c_void_p()
        if not _KERNEL32.DuplicateHandle(
            current, handle, current, ctypes.byref(duplicate), 0, False, 0x00000002
        ):
            _WindowsPathAccess._raise_last_error("DuplicateHandle")
        try:
            fd = msvcrt.open_osfhandle(
                int(duplicate.value),
                os.O_BINARY | (os.O_RDONLY if "r" in mode else os.O_WRONLY),
            )
        except Exception:
            _WindowsPathAccess._close(duplicate)
            raise
        return os.fdopen(fd, mode)

    @staticmethod
    def _filetime_seconds(value: _FILETIME) -> float:
        ticks = (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
        return max(0.0, ticks / 10_000_000.0 - 11644473600.0)

    @staticmethod
    def _hash_handle(handle) -> str:
        digest = hashlib.sha256()
        with _WindowsPathAccess._file_object(handle, "rb") as stream:
            stream.seek(0)
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _copy_dacl(source_handle, destination_handle) -> None:
        """Preserve the existing target DACL across atomic content replacement."""
        dacl = ctypes.c_void_p()
        security_descriptor = ctypes.c_void_p()
        # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION=0x4.
        # PROTECTED_DACL_SECURITY_INFORMATION preserves a source DACL that
        # explicitly disables inheritance; without it SetSecurityInfo may
        # re-enable inheritance from the destination's parent directory.
        dacl_control = wintypes.WORD()
        descriptor_revision = wintypes.DWORD()
        status = _ADVAPI32.GetSecurityInfo(
            source_handle, 1, 0x00000004,
            None, None, ctypes.byref(dacl), None,
            ctypes.byref(security_descriptor),
        )
        if status != 0:
            raise RFSException(
                "SECURITY_DESCRIPTOR_ERROR",
                f"GetSecurityInfo failed (WinError {status})",
            )
        try:
            if not _ADVAPI32.GetSecurityDescriptorControl(
                security_descriptor, ctypes.byref(dacl_control),
                ctypes.byref(descriptor_revision),
            ):
                raise RFSException(
                    "SECURITY_DESCRIPTOR_ERROR",
                    f"GetSecurityDescriptorControl failed (WinError {ctypes.get_last_error()})",
                )
            security_information = 0x00000004
            SE_DACL_PROTECTED = 0x1000
            PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
            if dacl_control.value & SE_DACL_PROTECTED:
                security_information |= PROTECTED_DACL_SECURITY_INFORMATION
            status = _ADVAPI32.SetSecurityInfo(
                destination_handle, 1, security_information,
                None, None, dacl, None,
            )
            if status != 0:
                raise RFSException(
                    "SECURITY_DESCRIPTOR_ERROR",
                    f"SetSecurityInfo failed (WinError {status})",
                )
        finally:
            if security_descriptor:
                _KERNEL32.LocalFree(security_descriptor)

    def stat(self, relative_path: str) -> Dict[str, Any]:
        parts = validate_relative_path(relative_path)
        try:
            with self._target(
                parts, GENERIC_READ | FILE_READ_ATTRIBUTES
            ) as (handle, info, _, _, _):
                is_dir = bool(info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)
                size = 0 if is_dir else (
                    (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
                )
                digest = None if is_dir else self._hash_handle(handle)
                return {
                    "success": True,
                    "exists": True,
                    "is_dir": is_dir,
                    "size": size,
                    "sha256": digest,
                    "version": digest,
                    "mtime": self._filetime_seconds(info.ftLastWriteTime),
                }
        except RFSException as exc:
            if exc.code == "NOT_FOUND":
                return {
                    "success": True,
                    "exists": False,
                    "is_dir": False,
                    "size": 0,
                    "sha256": None,
                    "version": None,
                }
            raise

    def list_dir(
        self, relative_path: str, cursor: Optional[str], limit: int
    ) -> Dict[str, Any]:
        parts = validate_relative_path(relative_path)
        if cursor is None:
            start = 0
        else:
            try:
                if not isinstance(cursor, str) or not cursor.isdecimal():
                    raise ValueError
                start = int(cursor)
            except (TypeError, ValueError) as exc:
                raise RFSException(
                    "INVALID_PAGINATION", "cursor must be a non-negative integer string"
                ) from exc
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise RFSException(
                "INVALID_PAGINATION", "limit must be between 1 and 1000"
            )
        with self._target(parts) as (handle, info, path, root_final, root_volume):
            if not info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
                raise RFSException("NOT_DIRECTORY", "list target is not a directory")
            items = []
            try:
                with os.scandir(self._native_path(path)) as iterator:
                    for entry in iterator:
                        if entry.name.startswith(".__airbridge_rfs_"):
                            continue
                        try:
                            child_handle = self._open_handle(
                                entry.path,
                                FILE_READ_ATTRIBUTES,
                                FILE_FLAG_BACKUP_SEMANTICS,
                            )
                            try:
                                child_info = self._info(child_handle)
                                if child_info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                                    continue
                                is_dir = bool(child_info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)
                                if not is_dir and int(child_info.nNumberOfLinks) > 1:
                                    continue
                                child_final = self._final_path(child_handle)
                                if (
                                    int(child_info.dwVolumeSerialNumber) != root_volume
                                    or not self._contained(root_final, child_final)
                                ):
                                    continue
                                size = 0 if is_dir else (
                                    (int(child_info.nFileSizeHigh) << 32)
                                    | int(child_info.nFileSizeLow)
                                )
                                items.append({
                                    "name": entry.name,
                                    "is_dir": is_dir,
                                    "size": size,
                                    "sha256": None,
                                })
                            finally:
                                self._close(child_handle)
                        except (OSError, RFSException) as exc:
                            # A file held with an incompatible share mode may
                            # still be safely represented using directory-entry
                            # metadata. Keep ordinary locked files visible and
                            # make their content hash explicitly unavailable.
                            error_code = getattr(exc, "code", None)
                            winerror = getattr(exc, "winerror", None)
                            if error_code not in ("ACCESS_DENIED", "PATH_IN_USE") and winerror not in (5, 32):
                                continue
                            try:
                                entry_info = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            entry_attributes = getattr(entry_info, "st_file_attributes", 0)
                            entry_is_dir = stat_module.S_ISDIR(entry_info.st_mode)
                            if (
                                entry_attributes & FILE_ATTRIBUTE_REPARSE_POINT
                                or (not entry_is_dir and int(getattr(entry_info, "st_nlink", 1)) > 1)
                            ):
                                continue
                            items.append({
                                "name": entry.name,
                                "is_dir": entry_is_dir,
                                "size": 0 if entry_is_dir else int(entry_info.st_size),
                                "sha256": None,
                            })
                            continue
            except OSError as exc:
                raise RFSException(
                    "DIRECTORY_READ_FAILED", "directory enumeration failed"
                ) from exc
            items.sort(key=lambda item: (item["name"].casefold(), item["name"]))
            page = items[start:start + limit]
            # Hash only the selected page. Re-open each file with
            # OPEN_REPARSE_POINT and revalidate its identity before reading;
            # inaccessible/locked files remain visible with sha256=null.
            for item in page:
                if item["is_dir"]:
                    continue
                entry_path = ntpath.join(path, item["name"])
                try:
                    hash_handle = self._open_handle(
                        entry_path, GENERIC_READ | FILE_READ_ATTRIBUTES, 0
                    )
                    try:
                        hash_info = self._info(hash_handle)
                        if (
                            hash_info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT
                            or int(hash_info.nNumberOfLinks) > 1
                            or int(hash_info.dwVolumeSerialNumber) != root_volume
                            or not self._contained(root_final, self._final_path(hash_handle))
                            or hash_info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY
                        ):
                            item["sha256"] = None
                            continue
                        item["sha256"] = self._hash_handle(hash_handle)
                    finally:
                        self._close(hash_handle)
                except (OSError, RFSException):
                    # A normal file that cannot currently be read is not a
                    # hidden path: retain its metadata and make hash absence explicit.
                    item["sha256"] = None
            while page:
                candidate = {
                    "success": True,
                    "path": relative_path,
                    "items": page,
                    "next_cursor": str(start + len(page))
                    if start + len(page) < len(items) else None,
                }
                encoded_size = len(json.dumps(
                    candidate, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8"))
                if encoded_size <= MAX_RFS_RESULT_BYTES:
                    break
                if len(page) == 1:
                    raise RFSException(
                        "SIZE_LIMIT", "one directory entry exceeds the RFS response size limit"
                    )
                page = page[:max(1, len(page) // 2)]
            next_index = start + len(page)
            return {
                "success": True,
                "path": relative_path,
                "items": page,
                "next_cursor": str(next_index) if next_index < len(items) else None,
            }

    def read_file(
        self, relative_path: str, offset: int, length: Optional[int], max_bytes: int
    ) -> Dict[str, Any]:
        parts = validate_relative_path(relative_path, allow_root=False)
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
            or offset > (2**63 - 1)
        ):
            raise RFSException("INVALID_ARGUMENT", "offset must be a non-negative 64-bit integer")
        if length is not None and (
            isinstance(length, bool) or not isinstance(length, int) or length < 0
        ):
            raise RFSException("INVALID_ARGUMENT", "length must be a non-negative integer or null")
        if length is not None and length > max_bytes:
            raise RFSException("SIZE_LIMIT", f"read length exceeds the {max_bytes}-byte RFS limit")
        with self._target(
            parts, GENERIC_READ | FILE_READ_ATTRIBUTES
        ) as (handle, info, _, _, _):
            if info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
                raise RFSException("IS_DIRECTORY", "read target is a directory")
            total_size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
            digest = self._hash_handle(handle)
            # Enforce the limit on the selected range, not the whole file:
            # an offset at or beyond EOF is a valid empty read even for a
            # file larger than the per-call transfer limit.
            selected_length = max(0, total_size - offset) if length is None else length
            if selected_length > max_bytes:
                raise RFSException("SIZE_LIMIT", "read result exceeds the RFS limit")
            with self._file_object(handle, "rb") as stream:
                stream.seek(offset)
                raw = stream.read(selected_length)
            if len(raw) > max_bytes:
                raise RFSException("SIZE_LIMIT", "read result exceeds the RFS limit")
            return {
                "success": True,
                "encoding": "base64",
                "content": base64.b64encode(raw).decode("ascii"),
                "offset": offset,
                "bytes_read": len(raw),
                "total_size": total_size,
                "sha256": digest,
            }

    def _rename_handle(
        self, source_handle, destination_parent_handle, destination_name: str,
        replace_existing: bool,
    ) -> None:
        destination_directory = self._final_path(destination_parent_handle)
        absolute_destination = self._native_path(
            ntpath.join(destination_directory, destination_name)
        )
        # Use the documented common form (RootDirectory=NULL) and an absolute
        # path derived from the still-pinned, already-validated parent handle.
        # Include a UTF-16 NUL terminator for compatibility; FileNameLength
        # deliberately excludes that terminator.
        encoded_name = absolute_destination.encode("utf-16-le")
        offset = _FILE_RENAME_INFO_HEAD.FileNameLength.offset + ctypes.sizeof(wintypes.DWORD)
        size = offset + len(encoded_name) + ctypes.sizeof(wintypes.WCHAR)
        buffer = ctypes.create_string_buffer(size)
        head = ctypes.cast(buffer, ctypes.POINTER(_FILE_RENAME_INFO_HEAD)).contents
        head.ReplaceIfExists = 1 if replace_existing else 0
        head.RootDirectory = None
        head.FileNameLength = len(encoded_name)
        ctypes.memmove(ctypes.addressof(buffer) + offset, encoded_name, len(encoded_name))
        if not _KERNEL32.SetFileInformationByHandle(
            source_handle, FILE_RENAME_INFO_CLASS, buffer, size
        ):
            self._raise_last_error("SetFileInformationByHandle(FileRenameInfo)")

    @staticmethod
    def _mark_for_delete(handle) -> bool:
        disposition = _FILE_DISPOSITION_INFO()
        disposition.DeleteFile = 1
        return bool(_KERNEL32.SetFileInformationByHandle(
            handle, FILE_DISPOSITION_INFO_CLASS,
            ctypes.byref(disposition), ctypes.sizeof(disposition)
        ))

    def write_file(
        self, relative_path: str, raw: bytes, mode: str,
        expected_version: Optional[str], max_bytes: int,
    ) -> Dict[str, Any]:
        """Create/append/overwrite through a same-directory atomic replacement.

        Existing targets are opened with write and read-control rights before
        replacement. Their DACL is copied to the temporary file so replacing
        content does not silently broaden access via the parent directory ACL.
        """
        parts = validate_relative_path(relative_path, allow_root=False)
        if len(raw) > max_bytes:
            raise RFSException("SIZE_LIMIT", f"write exceeds the {max_bytes}-byte RFS limit")
        if mode not in ("create", "overwrite", "append"):
            raise RFSException("INVALID_ARGUMENT", "mode must be create, overwrite, or append")
        if expected_version is not None and (
            not isinstance(expected_version, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_version)
        ):
            raise RFSException("INVALID_ARGUMENT", "expected_version must be a SHA-256 hex string or null")

        destination_access = FILE_READ_ATTRIBUTES | FILE_ADD_FILE
        with self._parent_chain(
            parts[:-1], access=destination_access, missing_code="PARENT_NOT_FOUND"
        ) as (handles, parent_path, parent_handle, root_final, root_volume):
            destination_name = parts[-1]
            destination_path = ntpath.join(parent_path, destination_name)
            existing_handle = None
            temp_handle = None
            committed = False
            try:
                try:
                    if mode == "create":
                        probe = self._open_handle(
                            destination_path,
                            FILE_READ_ATTRIBUTES,
                            FILE_FLAG_BACKUP_SEMANTICS,
                        )
                        try:
                            probe_info = self._info(probe)
                            if probe_info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                                raise RFSException(
                                    "REPARSE_POINT_DENIED", "write target is a reparse point"
                                )
                            if probe_info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
                                raise RFSException("IS_DIRECTORY", "target path is a directory")
                        finally:
                            self._close(probe)
                        raise RFSException(
                            "ALREADY_EXISTS", "target file already exists"
                        )
                    existing_access = GENERIC_WRITE | READ_CONTROL | FILE_READ_ATTRIBUTES
                    if mode == "append" or expected_version is not None:
                        existing_access |= GENERIC_READ
                    existing_handle = self._open_handle(
                        destination_path,
                        existing_access,
                        FILE_FLAG_BACKUP_SEMANTICS,
                        share_mode=FILE_SHARE_READ,
                    )
                except RFSException as exc:
                    if mode == "create" and exc.code == "ALREADY_EXISTS":
                        raise
                    if exc.code != "NOT_FOUND":
                        raise

                existing_info = None
                existing_digest = None
                if existing_handle is not None:
                    existing_info = self._info(existing_handle)
                    if existing_info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                        raise RFSException("REPARSE_POINT_DENIED", "write target is a reparse point")
                    if existing_info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
                        raise RFSException("IS_DIRECTORY", "target path is a directory")
                    if int(existing_info.nNumberOfLinks) > 1:
                        raise RFSException("HARD_LINK_DENIED", "write target has multiple hard links")
                    existing_final = self._final_path(existing_handle)
                    if (
                        int(existing_info.dwVolumeSerialNumber) != root_volume
                        or not self._contained(root_final, existing_final)
                    ):
                        raise RFSException("PATH_ESCAPE_DENIED", "write target is outside the registered root")
                    if mode == "create":
                        raise RFSException("ALREADY_EXISTS", "target file already exists")
                    if mode == "append" or expected_version is not None:
                        existing_digest = self._hash_handle(existing_handle)
                elif mode in ("overwrite", "append"):
                    raise RFSException("NOT_FOUND", "target file does not exist")

                if expected_version is not None:
                    if existing_digest is None or not hmac.compare_digest(
                        existing_digest.casefold(), expected_version.casefold()
                    ):
                        raise RFSException("VERSION_CONFLICT", "target version does not match")

                temp_name = f".__airbridge_rfs_{uuid.uuid4().hex}.tmp"
                temp_path = ntpath.join(parent_path, temp_name)
                temp_handle = self._open_handle(
                    temp_path,
                    GENERIC_READ | GENERIC_WRITE | DELETE_ACCESS | READ_CONTROL | WRITE_DAC | FILE_READ_ATTRIBUTES,
                    FILE_FLAG_BACKUP_SEMANTICS,
                    CREATE_NEW,
                )
                temp_info = self._info(temp_handle)
                if (
                    temp_info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT
                    or temp_info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY
                ):
                    raise RFSException("TEMP_FILE_INVALID", "temporary RFS file is not a regular file")
                temp_final = self._final_path(temp_handle)
                if (
                    int(temp_info.dwVolumeSerialNumber) != root_volume
                    or not self._contained(root_final, temp_final)
                ):
                    raise RFSException("PATH_ESCAPE_DENIED", "temporary file is outside the registered root")

                if existing_handle is not None:
                    self._copy_dacl(existing_handle, temp_handle)

                with self._file_object(temp_handle, "wb") as destination_stream:
                    if mode == "append" and existing_handle is not None:
                        with self._file_object(existing_handle, "rb") as source_stream:
                            source_stream.seek(0)
                            while True:
                                chunk = source_stream.read(1024 * 1024)
                                if not chunk:
                                    break
                                destination_stream.write(chunk)
                    destination_stream.write(raw)
                    destination_stream.flush()

                if not _KERNEL32.FlushFileBuffers(temp_handle):
                    self._raise_last_error("FlushFileBuffers")
                final_size = (int(self._info(temp_handle).nFileSizeHigh) << 32) | int(
                    self._info(temp_handle).nFileSizeLow
                )
                final_digest = self._hash_handle(temp_handle)

                # The checked existing target is held without FILE_SHARE_DELETE
                # while validating/copying. Release it immediately before the
                # atomic rename; the held parent directory still pins the
                # destination namespace.
                if existing_handle is not None:
                    self._close(existing_handle)
                    existing_handle = None
                self._rename_handle(
                    temp_handle, parent_handle, destination_name,
                    replace_existing=(mode != "create"),
                )
                committed = True
                return {
                    "success": True,
                    "path": relative_path,
                    "size": final_size,
                    "sha256": final_digest,
                    "version": final_digest,
                }
            finally:
                if existing_handle is not None:
                    self._close(existing_handle)
                if temp_handle is not None:
                    if not committed:
                        self._mark_for_delete(temp_handle)
                    self._close(temp_handle)

    def make_dir(self, relative_path: str, parents: bool = False) -> Dict[str, Any]:
        parts = validate_relative_path(relative_path, allow_root=False)
        if not isinstance(parents, bool):
            raise RFSException("INVALID_ARGUMENT", "parents must be a boolean")
        with self._root_chain() as (handles, root_path, root_handle, root_final, root_volume):
            current = root_path
            for index, component in enumerate(parts):
                current = ntpath.join(current, component)
                is_target = index == len(parts) - 1
                try:
                    child_handle, _, _ = self._open_directory(
                        current, root_final=root_final
                    )
                except RFSException as exc:
                    if exc.code == "NOT_DIRECTORY":
                        if is_target:
                            raise RFSException("ALREADY_EXISTS", "path already exists") from exc
                        raise RFSException("PARENT_NOT_FOUND", "parent path is not a directory") from exc
                    if exc.code != "NOT_FOUND":
                        raise
                    if not is_target and not parents:
                        raise RFSException(
                            "PARENT_NOT_FOUND", "parent directory does not exist"
                        ) from exc
                    if not _KERNEL32.CreateDirectoryW(self._native_path(current), None):
                        self._raise_last_error("CreateDirectoryW")
                    child_handle, _, _ = self._open_directory(
                        current, root_final=root_final
                    )
                    handles.append(child_handle)
                else:
                    if is_target:
                        self._close(child_handle)
                        raise RFSException("ALREADY_EXISTS", "directory already exists")
                    handles.append(child_handle)
            return {
                "success": True,
                "path": relative_path,
                "created": True,
            }

    def move(
        self,
        source_relative_path: str,
        destination_relative_path: str,
        expected_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        source_parts = validate_relative_path(source_relative_path, allow_root=False)
        destination_parts = validate_relative_path(destination_relative_path, allow_root=False)
        source_normalized = "/".join(source_parts).casefold()
        destination_normalized = "/".join(destination_parts).casefold()
        if destination_normalized.startswith(source_normalized + "/"):
            raise RFSException("INVALID_MOVE", "a directory cannot be moved into itself")
        if expected_version is not None and (
            not isinstance(expected_version, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_version)
        ):
            raise RFSException("INVALID_ARGUMENT", "expected_version must be a SHA-256 hex string or null")

        with self._parent_chain(source_parts[:-1]) as (
            source_handles, source_parent, _, root_final, root_volume
        ):
            source_path = ntpath.join(source_parent, source_parts[-1])
            source_handle = self._open_handle(
                source_path,
                DELETE_ACCESS | GENERIC_READ | FILE_READ_ATTRIBUTES,
                FILE_FLAG_BACKUP_SEMANTICS,
            )
            try:
                source_info = self._info(source_handle)
                if source_info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                    raise RFSException("REPARSE_POINT_DENIED", "move source is a reparse point")
                is_dir = bool(source_info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)
                if not is_dir and int(source_info.nNumberOfLinks) > 1:
                    raise RFSException("HARD_LINK_DENIED", "move source has multiple hard links")
                source_final = self._final_path(source_handle)
                if (
                    int(source_info.dwVolumeSerialNumber) != root_volume
                    or not self._contained(root_final, source_final)
                ):
                    raise RFSException("PATH_ESCAPE_DENIED", "move source is outside the registered root")
                source_digest = None if is_dir else self._hash_handle(source_handle)
                if not is_dir and expected_version is not None and (
                    source_digest is None
                    or not hmac.compare_digest(
                        source_digest.casefold(), expected_version.casefold()
                    )
                ):
                    raise RFSException("VERSION_CONFLICT", "source version does not match")

                destination_access = FILE_READ_ATTRIBUTES | FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY
                with self._parent_chain(
                    destination_parts[:-1], access=destination_access,
                    missing_code="PARENT_NOT_FOUND",
                ) as (_, destination_parent, destination_parent_handle, _, destination_volume):
                    if destination_volume != root_volume:
                        raise RFSException("PATH_ESCAPE_DENIED", "move destination is on another volume")
                    destination_path = ntpath.join(destination_parent, destination_parts[-1])
                    try:
                        existing = self._open_handle(
                            destination_path,
                            FILE_READ_ATTRIBUTES,
                            FILE_FLAG_BACKUP_SEMANTICS,
                        )
                    except RFSException as exc:
                        if exc.code != "NOT_FOUND":
                            raise
                    else:
                        self._close(existing)
                        raise RFSException("ALREADY_EXISTS", "destination path already exists")
                    self._rename_handle(
                        source_handle, destination_parent_handle,
                        destination_parts[-1], replace_existing=False,
                    )
            finally:
                self._close(source_handle)
        return {
            "success": True,
            "source_relative_path": "/".join(source_parts),
            "destination_relative_path": "/".join(destination_parts),
            "root_id": self.root.root_id,
        }


    @staticmethod
    def _is_protected_delete_target(final_path: str) -> bool:
        normalized = ntpath.normcase(ntpath.normpath(final_path))
        protected_roots = []
        windows_buffer = ctypes.create_unicode_buffer(32768)
        windows_length = _KERNEL32.GetWindowsDirectoryW(windows_buffer, len(windows_buffer))
        if windows_length and windows_length < len(windows_buffer):
            protected_roots.append(windows_buffer.value)
        system_buffer = ctypes.create_unicode_buffer(32768)
        system_length = _KERNEL32.GetSystemDirectoryW(system_buffer, len(system_buffer))
        if system_length and system_length < len(system_buffer):
            protected_roots.append(system_buffer.value)
        for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            value = os.environ.get(key)
            if value:
                protected_roots.append(value)
        for protected in protected_roots:
            root = ntpath.normcase(ntpath.normpath(protected))
            try:
                if ntpath.commonpath((root, normalized)) == root:
                    return True
            except ValueError:
                continue
        protected_directory_names = {
            "$recycle.bin", "system volume information",
        }
        if any(
            component.casefold() in protected_directory_names
            for component in normalized.split("\\")
        ):
            return True
        if ntpath.basename(normalized).casefold() in {
            "pagefile.sys", "hiberfil.sys", "swapfile.sys", "dumpstack.log",
        }:
            return True
        return False

    def delete(self, relative_path: str) -> Dict[str, Any]:
        parts = validate_relative_path(relative_path, allow_root=False)
        with self._target(
            parts, DELETE_ACCESS | FILE_READ_ATTRIBUTES
        ) as (handle, info, path, root_final, root_volume):
            final_path = self._final_path(handle)
            if int(info.dwVolumeSerialNumber) != root_volume:
                raise RFSException("PATH_ESCAPE_DENIED", "delete target is on another volume")
            if self._is_protected_delete_target(final_path):
                raise RFSException(
                    "PROTECTED_PATH_DENIED",
                    "deleting Windows, Program Files, ProgramData, and protected system files is denied",
                )
            is_dir = bool(info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)
            if is_dir:
                try:
                    with os.scandir(self._native_path(path)) as iterator:
                        try:
                            next(iterator)
                        except StopIteration:
                            pass
                        else:
                            raise RFSException(
                                "DIRECTORY_NOT_EMPTY", "directory is not empty"
                            )
                except RFSException:
                    raise
                except OSError as exc:
                    raise RFSException(
                        "DIRECTORY_READ_FAILED", "cannot verify whether directory is empty"
                    ) from exc
            disposition = _FILE_DISPOSITION_INFO()
            disposition.DeleteFile = 1
            if not _KERNEL32.SetFileInformationByHandle(
                handle, FILE_DISPOSITION_INFO_CLASS,
                ctypes.byref(disposition), ctypes.sizeof(disposition)
            ):
                self._raise_last_error("SetFileInformationByHandle(FileDispositionInfo)")
        return {
            "success": True,
            "path": "/".join(parts),
            "deleted": True,
        }


class RFSService:
    """Root-aware RFS primitives. No remote Root Registry mutation is provided."""

    def __init__(
        self,
        registry: Optional[RootRegistry] = None,
        forbidden_final_roots: Sequence[str] = (),
    ):
        self.registry = registry if registry is not None else RootRegistry.from_machine_registry()
        self.forbidden_final_roots = tuple(forbidden_final_roots)

    def _root_and_access(self, root_id: Any, operation: str) -> RootConfig:
        root = self.registry.get(root_id)
        if operation not in root.allowed_ops:
            raise RFSException(
                "ROOT_OPERATION_DENIED",
                f"operation {operation!r} is not allowed for root {root.root_id!r}",
            )
        return root

    def execute(self, operation: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            if operation == "roots_list":
                return {"success": True, "roots": self.registry.list_roots()}
            if operation not in RFS_OPERATIONS:
                raise RFSException("UNSUPPORTED_OPERATION", f"unsupported RFS operation: {operation}")
            root = self._root_and_access(arguments.get("root_id"), operation)
            access = _WindowsPathAccess(root, forbidden_final_roots=self.forbidden_final_roots)
            relative_path = arguments.get("relative_path", "")
            if operation == "stat":
                return access.stat(relative_path)
            if operation == "list":
                return access.list_dir(
                    relative_path,
                    arguments.get("cursor"),
                    arguments.get("limit", DEFAULT_PAGE_SIZE),
                )
            if operation == "read":
                return access.read_file(
                    relative_path,
                    arguments.get("offset", 0),
                    arguments.get("length"),
                    root.max_read_bytes,
                )
            if operation == "write":
                encoded = arguments.get("content_base64")
                if not isinstance(encoded, str):
                    raise RFSException("INVALID_CONTENT", "content_base64 must be a string")
                try:
                    raw = base64.b64decode(encoded.encode("ascii"), validate=True)
                except (ValueError, UnicodeEncodeError) as exc:
                    raise RFSException("INVALID_CONTENT", "content_base64 is invalid") from exc
                return access.write_file(
                    relative_path,
                    raw,
                    arguments.get("mode", "create"),
                    arguments.get("expected_version"),
                    root.max_write_bytes,
                )
            if operation == "mkdir":
                return access.make_dir(
                    relative_path, arguments.get("parents", False)
                )
            if operation == "move":
                return access.move(
                    arguments.get("source_relative_path"),
                    arguments.get("destination_relative_path"),
                    arguments.get("expected_version"),
                )
            if operation == "delete":
                recursive = arguments.get("recursive", False)
                if not isinstance(recursive, bool):
                    raise RFSException("INVALID_ARGUMENT", "recursive must be a boolean")
                if recursive:
                    raise RFSException(
                        "RECURSIVE_DELETE_DISABLED",
                        "recursive delete is not implemented; only files and empty directories may be deleted",
                    )
                return access.delete(relative_path)
            raise RFSException("UNSUPPORTED_OPERATION", f"unsupported RFS operation: {operation}")
        except RFSException as exc:
            if operation == "list" and exc.code == "NOT_FOUND":
                exc = RFSException("NOT_DIRECTORY", "list target is not a directory")
            return {"success": False, "error": exc.as_error()}
        except Exception:
            # A low-level exception can occur after a mutation reached disk;
            # persist UNKNOWN rather than inviting an unsafe duplicate write.
            return {
                "success": False,
                "request_state": "unknown",
                "error": {
                    "code": "RFS_INTERNAL_ERROR",
                    "message": "unexpected local filesystem failure; operation outcome is unknown",
                },
            }



def dispatch_brokered_rfs_request(
    request: Mapping[str, Any], service: RFSService, broker: Any
) -> Dict[str, Any]:
    """Execute or replay one RFS logical operation under its stable UUID.

    req_id is a per-frame waiter key and is intentionally excluded from the
    broker digest. timeout and request_id are likewise transport/correlation
    metadata, not operation payload.
    """
    transport_id = request.get("req_id", 0)
    operation = request.get("rfs_action")
    request_id = request.get("request_id")

    def response(state: str, success: bool, **fields: Any) -> Dict[str, Any]:
        result = {
            "req_id": transport_id,
            "action": "rfs",
            "request_id": request_id,
            "request_state": state,
            "success": success,
        }
        result.update(fields)
        return result

    if not isinstance(operation, str) or not operation:
        return response("failed", False, error={
            "code": "INVALID_OPERATION", "message": "rfs_action is required"
        })
    if operation != "roots_list" and operation not in RFS_OPERATIONS:
        return response("failed", False, error={
            "code": "UNSUPPORTED_OPERATION", "message": f"unsupported RFS operation: {operation}"
        })
    try:
        normalized_id = str(uuid.UUID(request_id))
    except (ValueError, TypeError, AttributeError):
        return response("failed", False, error={
            "code": "INVALID_REQUEST_ID", "message": "request_id must be a UUID string"
        })

    allowed_arguments = {
        "roots_list": set(),
        "stat": {"root_id", "relative_path"},
        "list": {"root_id", "relative_path", "cursor", "limit"},
        "read": {"root_id", "relative_path", "offset", "length"},
        "write": {
            "root_id", "relative_path", "content_base64", "mode", "expected_version",
        },
        "mkdir": {"root_id", "relative_path", "parents"},
        "move": {
            "root_id", "source_relative_path", "destination_relative_path",
            "expected_version",
        },
        "delete": {"root_id", "relative_path", "recursive"},
    }[operation]
    envelope_fields = {"action", "req_id", "request_id", "rfs_action", "timeout"}
    unexpected = set(request.keys()) - allowed_arguments - envelope_fields
    if unexpected:
        return response("failed", False, error={
            "code": "UNEXPECTED_ARGUMENT",
            "message": "unexpected RFS request fields: " + ", ".join(sorted(map(str, unexpected))),
        })
    payload = {key: request[key] for key in sorted(allowed_arguments) if key in request}
    # Canonicalize contract defaults before Broker digesting; omitted and
    # explicitly supplied defaults represent the same logical operation.
    defaults = {
        "list": {"cursor": None, "limit": DEFAULT_PAGE_SIZE},
        "read": {"offset": 0, "length": None},
        "write": {"mode": "create", "expected_version": None},
        "mkdir": {"parents": False},
        "move": {"expected_version": None},
        "delete": {"recursive": False},
    }.get(operation, {})
    for key, value in defaults.items():
        payload.setdefault(key, value)
    try:
        outcome = broker.execute(
            normalized_id,
            f"rfs.{operation}",
            payload,
            lambda: service.execute(operation, payload),
        )
    except Exception as exc:
        # Broker/database failures are indeterminate: the operation may have
        # run before the durable result could be committed.
        return response("unknown", False, error={
            "code": "BROKER_STORAGE_ERROR",
            "message": "durable request status could not be confirmed; operation outcome is unknown",
        })

    disposition = outcome.get("disposition")
    if disposition == "conflict":
        return response("failed", False, error=outcome.get("error") or {
            "code": "REQUEST_ID_CONFLICT", "message": "request_id payload conflict"
        })
    if disposition == "capacity_rejected":
        return response("failed", False, error=outcome.get("error"))
    if disposition == "in_progress":
        return response("running", True, result=None)

    state = outcome.get("state")
    result = outcome.get("result") or {}
    if state == "unknown" or result.get("request_state") == "unknown":
        request_state = "unknown"
    elif state == "failed" or result.get("success") is False:
        request_state = "failed"
    else:
        request_state = "completed"
    return response(
        request_state,
        result.get("success", request_state == "completed"),
        result=result,
        **({"error": result["error"]} if result.get("error") else {}),
    )


# Dynamic Agent-Selected Workspace support.
WORKSPACE_OPERATIONS = frozenset({
    "workspace_open", "workspace_close",
    "workspace_list_open", "workspace_release",
    "workspace_stat", "workspace_list", "workspace_read",
    "workspace_write", "workspace_mkdir", "workspace_move",
    "workspace_delete",
})
WORKSPACE_MAX_PER_AGENT = 16
WORKSPACE_IDLE_TTL_SECONDS = 8 * 60 * 60
WORKSPACE_CLOSED_TOMBSTONE_SECONDS = 10 * 60
WORKSPACE_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_WORKSPACE_READ_OPS = ("stat", "list", "read")
_WORKSPACE_WRITE_OPS = tuple(sorted(RFS_OPERATIONS))


def _canonical_workspace_protected_roots(paths: Iterable[str]) -> Tuple[str, ...]:
    """Resolve existing protected directories to handle-derived final paths.

    Non-existent protected children are retained as normalized lexical paths so
    their future creation cannot silently make the protection list disappear.
    Existing reparse-point protected directories fail closed because their
    redirection cannot be safely represented by a simple path comparison.
    """
    if os.name != "nt":
        raise RFSException(
            "PLATFORM_UNSUPPORTED",
            "dynamic Workspace path protection requires Windows",
        )
    resolved = set()
    for raw_path in paths:
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        path = ntpath.normpath(os.path.expandvars(raw_path.strip()))
        drive, _tail = ntpath.splitdrive(path)
        if not ntpath.isabs(path) or not re.fullmatch(r"[A-Za-z]:", drive):
            # Workspace roots are local-drive-only. A non-local protected
            # profile path cannot overlap a permitted local fixed-drive root.
            continue
        if os.path.exists(path):
            handle = None
            try:
                handle = _WindowsPathAccess._open_handle(
                    path, FILE_READ_ATTRIBUTES, FILE_FLAG_BACKUP_SEMANTICS
                )
                info = _WindowsPathAccess._info(handle)
                if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                    raise RFSException(
                        "WORKSPACE_PROTECTION_UNAVAILABLE",
                        "a protected directory resolves through a reparse point",
                    )
                if not info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
                    path = ntpath.dirname(path)
                    if not path:
                        raise RFSException(
                            "WORKSPACE_PROTECTION_UNAVAILABLE",
                            "a protected path has no verifiable parent directory",
                        )
                    _WindowsPathAccess._close(handle)
                    handle = _WindowsPathAccess._open_handle(
                        path, FILE_READ_ATTRIBUTES, FILE_FLAG_BACKUP_SEMANTICS
                    )
                    info = _WindowsPathAccess._info(handle)
                    if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                        raise RFSException(
                            "WORKSPACE_PROTECTION_UNAVAILABLE",
                            "a protected parent directory is a reparse point",
                        )
                final_path = _WindowsPathAccess._final_path(handle)
            except RFSException as exc:
                # Some protected Windows profile/system directories deny
                # enumeration to a non-elevated AirBridge process. Retain the
                # canonical lexical boundary; a target traversing a reparse
                # point is independently rejected by _root_chain().
                if exc.code == "ACCESS_DENIED":
                    resolved.add(ntpath.normcase(ntpath.normpath(path)))
                    continue
                raise
            except Exception as exc:
                raise RFSException(
                    "WORKSPACE_PROTECTION_UNAVAILABLE",
                    "a protected directory could not be canonicalized",
                ) from exc
            finally:
                if handle is not None:
                    _WindowsPathAccess._close(handle)
            resolved.add(ntpath.normcase(ntpath.normpath(final_path)))
        else:
            resolved.add(ntpath.normcase(path))
    return tuple(sorted(resolved))


def get_workspace_protected_roots() -> Tuple[str, ...]:
    """Discover machine-wide Windows directories that dynamic Workspaces must deny.

    The ProfileList is read so sensitive subdirectories belonging to other local
    users are protected too. If that security inventory cannot be read, opening
    a dynamic Workspace fails closed.
    """
    if os.name != "nt":
        raise RFSException(
            "PLATFORM_UNSUPPORTED",
            "dynamic Workspace path protection requires Windows",
        )

    candidates: set[str] = set()

    def add(path: Optional[str]) -> None:
        if isinstance(path, str) and path.strip():
            candidates.add(ntpath.normpath(os.path.expandvars(path.strip())))

    def query_directory(api_name: str) -> str:
        api = getattr(_KERNEL32, api_name, None)
        if api is None:
            raise RFSException(
                "WORKSPACE_PROTECTION_UNAVAILABLE",
                f"Windows API {api_name} is unavailable",
            )
        buffer = ctypes.create_unicode_buffer(32768)
        length = api(buffer, len(buffer))
        if not length or length >= len(buffer):
            raise RFSException(
                "WORKSPACE_PROTECTION_UNAVAILABLE",
                f"Windows API {api_name} could not identify a protected directory",
            )
        return buffer.value

    add(query_directory("GetWindowsDirectoryW"))
    add(query_directory("GetSystemDirectoryW"))
    for variable in ("WINDIR", "SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData"):
        add(os.environ.get(variable))

    # Include each local profile, not only the account running AirBridge.
    profile_paths = set()
    try:
        import winreg
        access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList",
            0,
            access,
        ) as profile_list:
            profile_count = winreg.QueryInfoKey(profile_list)[0]
            for index in range(profile_count):
                sid = winreg.EnumKey(profile_list, index)
                try:
                    with winreg.OpenKey(profile_list, sid, 0, access) as profile_key:
                        profile_path, _value_type = winreg.QueryValueEx(
                            profile_key, "ProfileImagePath"
                        )
                except FileNotFoundError:
                    continue
                if not isinstance(profile_path, str) or not profile_path.strip():
                    continue
                profile = ntpath.normpath(os.path.expandvars(profile_path.strip()))
                profile_drive, _profile_tail = ntpath.splitdrive(profile)
                if not ntpath.isabs(profile) or not re.fullmatch(r"[A-Za-z]:", profile_drive):
                    # Roaming/UNC profiles are not candidates for a local fixed
                    # drive Workspace, but the current local profile is added
                    # separately below.
                    continue
                profile_paths.add(profile)
    except Exception as exc:
        raise RFSException(
            "WORKSPACE_PROTECTION_UNAVAILABLE",
            "the Windows local-user ProfileList could not be read",
        ) from exc

    current_profile = os.environ.get("USERPROFILE")
    if current_profile:
        profile_paths.add(ntpath.normpath(os.path.expandvars(current_profile)))
    public_profile = os.environ.get("PUBLIC")
    if public_profile:
        profile_paths.add(ntpath.normpath(os.path.expandvars(public_profile)))

    for profile in profile_paths:
        add(ntpath.join(profile, "AppData"))
        for name in (".gemini", ".ssh", ".aws", ".kube", ".gnupg", ".config"):
            add(ntpath.join(profile, name))

    # Explicitly protect the current user's application data even when its
    # ProfileList entry is incomplete or redirected.
    local_app_data = os.environ.get("LOCALAPPDATA")
    roaming_app_data = os.environ.get("APPDATA")
    user_profile = os.environ.get("USERPROFILE")
    if local_app_data:
        add(ntpath.join(local_app_data, "AirBridge"))
    if roaming_app_data:
        add(ntpath.join(roaming_app_data, "AirBridge"))
    if user_profile:
        add(ntpath.join(user_profile, "AppData"))

    # Protect the running executable and source installation directory.
    executable_dir = ntpath.dirname(os.path.abspath(sys.executable))
    source_dir = ntpath.dirname(os.path.abspath(__file__))
    add(executable_dir)
    add(source_dir)
    frozen_root = getattr(sys, "_MEIPASS", None)
    if isinstance(frozen_root, str):
        add(frozen_root)

    # Recycle Bin and volume metadata are reserved on every mounted volume.
    get_logical_drives = getattr(_KERNEL32, "GetLogicalDrives", None)
    if get_logical_drives is None:
        raise RFSException(
            "WORKSPACE_PROTECTION_UNAVAILABLE",
            "Windows logical drive inventory is unavailable",
        )
    get_logical_drives.restype = ctypes.c_uint32
    drive_mask = int(get_logical_drives())
    for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
        if drive_mask & (1 << index):
            drive_root = f"{letter}:\\"
            add(ntpath.join(drive_root, "$Recycle.Bin"))
            add(ntpath.join(drive_root, "System Volume Information"))

    return _canonical_workspace_protected_roots(candidates)


@dataclass
class _WorkspaceRecord:
    workspace_id: str
    owner_agent_id: str
    root: RootConfig
    mode: str
    forbidden_final_roots: Tuple[str, ...]
    created_at: float
    last_accessed_at: float
    active_operations: int = 0
    closing: bool = False
    closed: bool = False


class WorkspaceRegistry:
    """Thread-safe, in-memory registry for Agent-owned dynamic Workspaces."""

    def __init__(
        self,
        *,
        protected_roots_provider=None,
        path_access_factory=None,
        max_workspaces_per_agent: int = WORKSPACE_MAX_PER_AGENT,
        idle_ttl_seconds: float = WORKSPACE_IDLE_TTL_SECONDS,
        clock=None,
    ):
        if (
            isinstance(max_workspaces_per_agent, bool)
            or not isinstance(max_workspaces_per_agent, int)
            or max_workspaces_per_agent < 1
        ):
            raise ValueError("max_workspaces_per_agent must be a positive integer")
        if (
            isinstance(idle_ttl_seconds, bool)
            or not isinstance(idle_ttl_seconds, (int, float))
            or not math.isfinite(float(idle_ttl_seconds))
            or idle_ttl_seconds <= 0
        ):
            raise ValueError("idle_ttl_seconds must be a finite positive number")
        self._condition = threading.Condition(threading.RLock())
        self._records: Dict[str, _WorkspaceRecord] = {}
        self._closed_owners: Dict[str, Tuple[str, float]] = {}
        self._protected_roots_provider = protected_roots_provider or get_workspace_protected_roots
        self._path_access_factory = path_access_factory or _WindowsPathAccess
        self.max_workspaces_per_agent = max_workspaces_per_agent
        self.idle_ttl_seconds = float(idle_ttl_seconds)
        self._clock = clock or time.monotonic

    @staticmethod
    def _owner_id(value: Any) -> str:
        if not isinstance(value, str):
            raise RFSException("INVALID_OWNER", "owner_agent_id must be a string")
        normalized = value.strip().lower()
        if not WORKSPACE_OWNER_RE.fullmatch(normalized):
            raise RFSException("INVALID_OWNER", "owner_agent_id has an invalid Agent ID format")
        return normalized

    def _mark_closed_locked(self, record: _WorkspaceRecord, now: float) -> None:
        record.closed = True
        record.closing = True
        self._records.pop(record.workspace_id, None)
        self._closed_owners[record.workspace_id] = (
            record.owner_agent_id, now + WORKSPACE_CLOSED_TOMBSTONE_SECONDS
        )

    def _purge_expired_locked(self, now: float) -> None:
        expired = [
            record for record in self._records.values()
            if record.active_operations == 0
            and (record.closing or now - record.last_accessed_at >= self.idle_ttl_seconds)
        ]
        for record in expired:
            self._mark_closed_locked(record, now)
        for workspace_id, (_owner, expires_at) in list(self._closed_owners.items()):
            if expires_at <= now:
                self._closed_owners.pop(workspace_id, None)

    def open(self, *, owner_agent_id: Any, path: Any, mode: Any = "rw") -> Dict[str, Any]:
        owner = self._owner_id(owner_agent_id)
        if mode not in ("ro", "rw"):
            raise RFSException("INVALID_MODE", "mode must be 'ro' or 'rw'")
        if not isinstance(path, str) or not path or path != path.strip():
            raise RFSException(
                "WORKSPACE_PATH_INVALID",
                "path must be a non-empty canonical path without surrounding whitespace",
            )

        now = self._clock()
        with self._condition:
            self._purge_expired_locked(now)
            current_count = sum(
                1 for item in self._records.values() if item.owner_agent_id == owner
            )
            if current_count >= self.max_workspaces_per_agent:
                raise RFSException(
                    "WORKSPACE_LIMIT_REACHED",
                    f"Agent {owner!r} already has the maximum active Workspace count",
                )

        allowed_ops = list(_WORKSPACE_READ_OPS if mode == "ro" else _WORKSPACE_WRITE_OPS)
        workspace_id = str(uuid.uuid4())
        try:
            candidate = RootConfig.from_mapping({
                "root_id": workspace_id,
                "path": path,
                "enabled": True,
                "allowed_ops": allowed_ops,
                "max_read_bytes": MAX_RFS_IO_BYTES,
                "max_write_bytes": MAX_RFS_IO_BYTES,
            })
        except RFSException as exc:
            if exc.code in ("ROOT_PATH_INVALID", "ROOT_REGISTRY_INVALID"):
                raise RFSException(
                    "WORKSPACE_PATH_INVALID",
                    "requested Workspace path is not a valid canonical local directory path",
                ) from exc
            raise
        try:
            protected_roots = tuple(self._protected_roots_provider())
            path_access = self._path_access_factory(
                candidate, forbidden_final_roots=protected_roots
            )
            with path_access._root_chain() as (
                _handles, _root_path, _root_handle, root_final, _root_volume
            ):
                canonical_path = root_final
        except RFSException as exc:
            if exc.code in ("RESERVED_PATH_DENIED",):
                raise RFSException(
                    "WORKSPACE_PATH_PROTECTED",
                    "requested Workspace overlaps a protected system or security directory",
                ) from exc
            if exc.code in ("ROOT_PATH_INVALID", "ROOT_DRIVE_DENIED", "NOT_FOUND", "NOT_DIRECTORY"):
                raise RFSException(
                    "WORKSPACE_PATH_INVALID",
                    "requested Workspace must be an existing local fixed-drive directory",
                ) from exc
            raise
        except Exception as exc:
            raise RFSException(
                "WORKSPACE_PATH_INVALID",
                "requested Workspace could not be safely validated",
            ) from exc

        root = RootConfig.from_mapping({
            "root_id": workspace_id,
            "path": canonical_path,
            "enabled": True,
            "allowed_ops": allowed_ops,
            "max_read_bytes": MAX_RFS_IO_BYTES,
            "max_write_bytes": MAX_RFS_IO_BYTES,
        })
        created = self._clock()
        record = _WorkspaceRecord(
            workspace_id=workspace_id,
            owner_agent_id=owner,
            root=root,
            mode=mode,
            forbidden_final_roots=protected_roots,
            created_at=created,
            last_accessed_at=created,
        )
        with self._condition:
            self._purge_expired_locked(created)
            current_count = sum(
                1 for item in self._records.values() if item.owner_agent_id == owner
            )
            if current_count >= self.max_workspaces_per_agent:
                raise RFSException(
                    "WORKSPACE_LIMIT_REACHED",
                    f"Agent {owner!r} already has the maximum active Workspace count",
                )
            self._records[workspace_id] = record
            self._condition.notify_all()
        return {
            "success": True,
            "workspace_id": workspace_id,
            "mode": mode,
            "allowed_ops": list(root.allowed_ops),
            "max_read_bytes": root.max_read_bytes,
            "max_write_bytes": root.max_write_bytes,
        }

    def _lookup_locked(self, workspace_id: Any) -> _WorkspaceRecord:
        if not isinstance(workspace_id, str):
            raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found")
        try:
            normalized_id = str(uuid.UUID(workspace_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found") from exc
        record = self._records.get(normalized_id)
        if record is None or record.closed:
            raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found or has expired")
        if self._clock() - record.last_accessed_at >= self.idle_ttl_seconds and record.active_operations == 0:
            self._mark_closed_locked(record, self._clock())
            raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found or has expired")
        return record

    @contextmanager
    def lease(self, workspace_id: Any, owner_agent_id: Any):
        owner = self._owner_id(owner_agent_id)
        with self._condition:
            self._purge_expired_locked(self._clock())
            record = self._lookup_locked(workspace_id)
            if record.owner_agent_id != owner:
                raise RFSException(
                    "WORKSPACE_OWNERSHIP_DENIED",
                    "Workspace belongs to a different Agent",
                )
            if record.closing:
                raise RFSException("WORKSPACE_CLOSED", "Workspace is closing or closed")
            record.active_operations += 1
            record.last_accessed_at = self._clock()
        try:
            yield record
        finally:
            with self._condition:
                record.active_operations = max(0, record.active_operations - 1)
                record.last_accessed_at = self._clock()
                self._condition.notify_all()

    def close(self, *, workspace_id: Any, owner_agent_id: Any, timeout: float = 5.0) -> Dict[str, Any]:
        owner = self._owner_id(owner_agent_id)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or timeout < 0
        ):
            raise RFSException(
                "INVALID_ARGUMENT",
                "close timeout must be a finite non-negative number",
            )
        deadline = time.monotonic() + float(timeout)
        try:
            normalized_workspace_id = str(uuid.UUID(workspace_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found") from exc
        with self._condition:
            self._purge_expired_locked(self._clock())
            record = self._records.get(normalized_workspace_id)
            if record is None:
                tombstone = self._closed_owners.get(normalized_workspace_id)
                if tombstone and tombstone[0] == owner:
                    return {
                        "success": True,
                        "workspace_id": normalized_workspace_id,
                        "closed": True,
                        "already_closed": True,
                    }
                if tombstone and tombstone[0] != owner:
                    raise RFSException("WORKSPACE_OWNERSHIP_DENIED", "Workspace belongs to a different Agent")
                raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found")
            if record.owner_agent_id != owner:
                raise RFSException(
                    "WORKSPACE_OWNERSHIP_DENIED",
                    "Workspace belongs to a different Agent",
                )
            record.closing = True
            while record.active_operations:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RFSException(
                        "WORKSPACE_BUSY",
                        "Workspace operations did not drain before close timeout",
                    )
                self._condition.wait(timeout=remaining)
            self._mark_closed_locked(record, self._clock())
            self._condition.notify_all()
            return {"success": True, "workspace_id": record.workspace_id, "closed": True}

    def clear_after_drain(self) -> bool:
        """Drop all in-memory handles only after Worker/Broker execution has drained."""
        with self._condition:
            if any(record.active_operations for record in self._records.values()):
                return False
            for record in self._records.values():
                record.closed = True
                record.closing = True
            self._records.clear()
            self._closed_owners.clear()
            self._condition.notify_all()
            return True

    def list_active(self, *, owner_agent_id: Any) -> Dict[str, Any]:
        """Return non-sensitive metadata for this Agent's active Workspaces."""
        owner = self._owner_id(owner_agent_id)
        now = self._clock()
        with self._condition:
            self._purge_expired_locked(now)
            items = []
            for record in self._records.values():
                if record.owner_agent_id != owner:
                    continue
                items.append({
                    "workspace_id": record.workspace_id,
                    "mode": record.mode,
                    "allowed_ops": list(record.root.allowed_ops),
                    "active_operations": int(record.active_operations),
                    "closing": bool(record.closing),
                    "idle_seconds": round(max(0.0, now - record.last_accessed_at), 3),
                    "age_seconds": round(max(0.0, now - record.created_at), 3),
                })
            items.sort(key=lambda item: (-item["idle_seconds"], item["workspace_id"]))
            return {
                "success": True,
                "active_count": len(items),
                "max_workspaces_per_agent": self.max_workspaces_per_agent,
                "idle_ttl_seconds": self.idle_ttl_seconds,
                "workspaces": items,
            }

    def release(
        self,
        *,
        owner_agent_id: Any,
        workspace_id: Any = None,
        idle_only: Any = True,
        timeout: float = 5.0,
    ) -> Dict[str, Any]:
        """Release one owned Workspace or reclaim all idle owned Workspaces.

        Never touches another Agent's handles. When ``idle_only`` is True,
        handles with in-flight operations are skipped instead of blocked.
        """
        owner = self._owner_id(owner_agent_id)
        if not isinstance(idle_only, bool):
            raise RFSException("INVALID_ARGUMENT", "idle_only must be a boolean")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or timeout < 0
        ):
            raise RFSException(
                "INVALID_ARGUMENT",
                "release timeout must be a finite non-negative number",
            )
        normalized_target: Optional[str] = None
        if workspace_id is not None:
            try:
                normalized_target = str(uuid.UUID(workspace_id))
            except (TypeError, ValueError, AttributeError) as exc:
                raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found") from exc

        released: List[str] = []
        skipped_busy: List[str] = []
        deadline = time.monotonic() + float(timeout)

        with self._condition:
            now = self._clock()
            self._purge_expired_locked(now)
            if normalized_target is not None:
                record = self._records.get(normalized_target)
                if record is None:
                    tombstone = self._closed_owners.get(normalized_target)
                    if tombstone and tombstone[0] != owner:
                        raise RFSException(
                            "WORKSPACE_OWNERSHIP_DENIED",
                            "Workspace belongs to a different Agent",
                        )
                    if tombstone and tombstone[0] == owner:
                        remaining = sum(
                            1 for r in self._records.values() if r.owner_agent_id == owner
                        )
                        return {
                            "success": True,
                            "released_workspace_ids": [],
                            "skipped_busy_workspace_ids": [],
                            "already_closed": True,
                            "remaining_active_count": remaining,
                        }
                    raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found")
                if record.owner_agent_id != owner:
                    raise RFSException(
                        "WORKSPACE_OWNERSHIP_DENIED",
                        "Workspace belongs to a different Agent",
                    )
                targets = [record]
            else:
                targets = [
                    record for record in self._records.values()
                    if record.owner_agent_id == owner
                ]

            for record in list(targets):
                if idle_only and record.active_operations > 0:
                    skipped_busy.append(record.workspace_id)
                    continue
                record.closing = True
                while record.active_operations > 0:
                    remaining_wait = deadline - time.monotonic()
                    if remaining_wait <= 0:
                        skipped_busy.append(record.workspace_id)
                        break
                    self._condition.wait(timeout=remaining_wait)
                if record.active_operations == 0 and record.workspace_id in self._records:
                    self._mark_closed_locked(record, self._clock())
                    released.append(record.workspace_id)

            remaining_active = sum(
                1 for r in self._records.values() if r.owner_agent_id == owner
            )
            self._condition.notify_all()
            return {
                "success": True,
                "released_workspace_ids": released,
                "skipped_busy_workspace_ids": skipped_busy,
                "remaining_active_count": remaining_active,
            }

    def active_count(self, owner_agent_id: Optional[str] = None) -> int:
        with self._condition:
            self._purge_expired_locked(self._clock())
            owner = self._owner_id(owner_agent_id) if owner_agent_id is not None else None
            return sum(
                1 for record in self._records.values()
                if owner is None or record.owner_agent_id == owner
            )


class _WorkspaceSingleRootRegistry:
    """Minimal RFS registry view exposing exactly one already-owned Workspace root."""

    def __init__(self, root: RootConfig):
        self._root = root

    def get(self, root_id: Any) -> RootConfig:
        if root_id != self._root.root_id:
            raise RFSException("WORKSPACE_NOT_FOUND", "Workspace was not found")
        return self._root


class WorkspaceService:
    """Owner-checked Workspace lifecycle and RFS operations."""

    _RFS_OPERATION_MAP = {
        "workspace_stat": "stat",
        "workspace_list": "list",
        "workspace_read": "read",
        "workspace_write": "write",
        "workspace_mkdir": "mkdir",
        "workspace_move": "move",
        "workspace_delete": "delete",
    }

    def __init__(self, registry: Optional[WorkspaceRegistry] = None):
        self.registry = registry if registry is not None else WorkspaceRegistry()

    def execute(self, operation: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            if not isinstance(arguments, Mapping):
                raise RFSException("INVALID_ARGUMENT", "Workspace arguments must be an object")
            if operation == "workspace_open":
                return self.registry.open(
                    owner_agent_id=arguments.get("owner_agent_id"),
                    path=arguments.get("path"),
                    mode=arguments.get("mode", "rw"),
                )
            if operation == "workspace_close":
                return self.registry.close(
                    owner_agent_id=arguments.get("owner_agent_id"),
                    workspace_id=arguments.get("workspace_id"),
                )
            if operation == "workspace_list_open":
                return self.registry.list_active(
                    owner_agent_id=arguments.get("owner_agent_id"),
                )
            if operation == "workspace_release":
                return self.registry.release(
                    owner_agent_id=arguments.get("owner_agent_id"),
                    workspace_id=arguments.get("workspace_id"),
                    idle_only=arguments.get("idle_only", True),
                )
            mapped_operation = self._RFS_OPERATION_MAP.get(operation)
            if mapped_operation is None:
                raise RFSException("UNSUPPORTED_OPERATION", f"unsupported Workspace operation: {operation}")
            workspace_id = arguments.get("workspace_id")
            owner_agent_id = arguments.get("owner_agent_id")
            with self.registry.lease(workspace_id, owner_agent_id) as record:
                rfs_arguments = {
                    key: value for key, value in arguments.items()
                    if key not in ("workspace_id", "owner_agent_id")
                }
                rfs_arguments["root_id"] = record.root.root_id
                if mapped_operation == "delete":
                    # P2-03C Workspace deletion is intentionally non-recursive,
                    # even though the lower-level legacy RFS primitive supports it.
                    rfs_arguments["recursive"] = False
                service = RFSService(
                    _WorkspaceSingleRootRegistry(record.root),
                    forbidden_final_roots=record.forbidden_final_roots,
                )
                result = service.execute(mapped_operation, rfs_arguments)
                if result.get("success") is True:
                    result["workspace_id"] = record.workspace_id
                return result
        except RFSException as exc:
            return {"success": False, "error": exc.as_error()}
        except Exception:
            return {
                "success": False,
                "request_state": "unknown",
                "error": {
                    "code": "WORKSPACE_INTERNAL_ERROR",
                    "message": "unexpected Workspace failure; operation outcome is unknown",
                },
            }


def dispatch_brokered_workspace_request(
    request: Mapping[str, Any], service: WorkspaceService, broker: Any
) -> Dict[str, Any]:
    """Broker one logical Workspace operation using the existing durable UUID contract."""
    transport_id = request.get("req_id", 0)
    operation = request.get("rfs_action")
    request_id = request.get("request_id")

    def response(state: str, success: bool, **fields: Any) -> Dict[str, Any]:
        result = {
            "req_id": transport_id,
            "action": "rfs",
            "rfs_action": operation,
            "request_id": request_id,
            "request_state": state,
            "success": success,
        }
        result.update(fields)
        return result

    if not isinstance(operation, str) or operation not in WORKSPACE_OPERATIONS:
        return response("failed", False, error={
            "code": "UNSUPPORTED_OPERATION",
            "message": "rfs_action must be a supported workspace operation",
        })
    try:
        normalized_id = str(uuid.UUID(request_id))
    except (ValueError, TypeError, AttributeError):
        return response("failed", False, error={
            "code": "INVALID_REQUEST_ID",
            "message": "request_id must be a UUID string",
        })

    allowed_arguments = {
        "workspace_open": {"owner_agent_id", "path", "mode"},
        "workspace_close": {"owner_agent_id", "workspace_id"},
        "workspace_list_open": {"owner_agent_id"},
        "workspace_release": {"owner_agent_id", "workspace_id", "idle_only"},
        "workspace_stat": {"owner_agent_id", "workspace_id", "relative_path"},
        "workspace_list": {"owner_agent_id", "workspace_id", "relative_path", "cursor", "limit"},
        "workspace_read": {"owner_agent_id", "workspace_id", "relative_path", "offset", "length"},
        "workspace_write": {
            "owner_agent_id", "workspace_id", "relative_path",
            "content_base64", "mode", "expected_version",
        },
        "workspace_mkdir": {"owner_agent_id", "workspace_id", "relative_path", "parents"},
        "workspace_move": {
            "owner_agent_id", "workspace_id", "source_relative_path",
            "destination_relative_path", "expected_version",
        },
        "workspace_delete": {"owner_agent_id", "workspace_id", "relative_path"},
    }[operation]
    envelope_fields = {"action", "req_id", "request_id", "rfs_action", "timeout"}
    unexpected = set(request.keys()) - allowed_arguments - envelope_fields
    if unexpected:
        return response("failed", False, error={
            "code": "UNEXPECTED_ARGUMENT",
            "message": "unexpected Workspace request fields: " + ", ".join(sorted(map(str, unexpected))),
        })
    payload = {key: request[key] for key in sorted(allowed_arguments) if key in request}
    defaults = {
        "workspace_open": {"mode": "rw"},
        "workspace_release": {"workspace_id": None, "idle_only": True},
        "workspace_stat": {"relative_path": ""},
        "workspace_list": {"relative_path": "", "cursor": None, "limit": DEFAULT_PAGE_SIZE},
        "workspace_read": {"relative_path": "", "offset": 0, "length": None},
        "workspace_write": {"mode": "create", "expected_version": None},
        "workspace_mkdir": {"parents": False},
        "workspace_move": {"expected_version": None},
    }.get(operation, {})
    for key, value in defaults.items():
        payload.setdefault(key, value)
    try:
        outcome = broker.execute(
            normalized_id,
            f"workspace.{operation}",
            payload,
            lambda: service.execute(operation, payload),
        )
    except Exception:
        return response("unknown", False, error={
            "code": "BROKER_STORAGE_ERROR",
            "message": "durable Workspace request status could not be confirmed",
        })

    disposition = outcome.get("disposition")
    if disposition == "conflict":
        return response("failed", False, error=outcome.get("error") or {
            "code": "REQUEST_ID_CONFLICT", "message": "request_id payload conflict"
        })
    if disposition == "capacity_rejected":
        return response("failed", False, error=outcome.get("error"))
    if disposition == "in_progress":
        return response("running", True, result=None)

    state = outcome.get("state")
    result = outcome.get("result") or {}
    if state == "unknown" or result.get("request_state") == "unknown":
        request_state = "unknown"
    elif state == "failed" or result.get("success") is False:
        request_state = "failed"
    else:
        request_state = "completed"
    return response(
        request_state,
        result.get("success", request_state == "completed"),
        result=result,
        **({"error": result["error"]} if result.get("error") else {}),
    )
