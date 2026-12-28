# -*- coding: utf-8 -*-
"""Plain-text OrCAD Capture 17.2 ``.opj`` project file generator.

IMPORTANT: OrCAD Capture 17.2 ``.opj`` files are **plain-text Lisp-like
S-expressions** (``(ExpressProject ...)``), NOT binary OLE compound documents.
Use ``make_opj_text()`` / ``write_opj_file()`` instead of uploading placeholders.
"""
from __future__ import annotations

import ntpath
from pathlib import Path, PureWindowsPath


def make_opj_text(stem: str, remote_dir: str, *, session_user: str = "Administrator") -> str:
    """Return a valid plain-text Capture 17.2 ``.opj`` referencing ``<remote_dir>\\<stem>.dsn``."""
    clean_stem = str(stem or "").strip()
    if not clean_stem:
        raise ValueError("stem must be non-empty")
    if any(ch in clean_stem for ch in ("\\", "/", '"', "\r", "\n", "\x00")):
        raise ValueError(f"stem contains invalid characters: {clean_stem!r}")

    clean_dir = str(remote_dir or "").strip().rstrip("\\/")
    if not clean_dir or not PureWindowsPath(clean_dir).is_absolute():
        raise ValueError(f"remote_dir must be an absolute Host-B Windows directory: {remote_dir!r}")
    if any(ch in clean_dir for ch in ('"', "\r", "\n", "\x00")):
        raise ValueError(f"remote_dir contains invalid characters: {remote_dir!r}")

    clean_user = str(session_user or "Administrator").replace('"', "").strip() or "Administrator"
    dsn_abs = ntpath.join(clean_dir.replace("/", "\\"), f"{clean_stem}.dsn")
    return (
        f'(ExpressProject "{clean_stem}"\r\n'
        '  (ProjectVersion "19981106")\r\n'
        '  (ProjectType "PCB")\r\n'
        '  (Folder "Design Resources"\r\n'
        '    (Folder "Library")\r\n'
        '    (NoModify)\r\n'
        f'    (File ".\\{clean_stem}.dsn"\r\n'
        '      (Type "Schematic Design"))\r\n'
        '    (BuildFileAddedOrDeleted "x")\r\n'
        '    (CompileFileAddedOrDeleted "x"))\r\n'
        '  (Folder "Outputs")\r\n'
        '  (Folder "Referenced Projects")\r\n'
        '  (PartMRUSelector)\r\n'
        '  (GlobalState\r\n'
        '    (FileView\r\n'
        '      (Path "Design Resources")\r\n'
        f'      (Path "Design Resources" "{dsn_abs}")\r\n'
        f'      (Path "Design Resources" "{dsn_abs}" "Schematic"))\r\n'
        '    (HierarchyView)\r\n'
        '    (Doc\r\n'
        '      (Type "COrCapturePMDoc")\r\n'
        '      (Frame\r\n'
        '        (Placement "44 2 3 -1 -1 -8 -31 0 200 0 150"))\r\n'
        '      (Tab 0)))\r\n'
        f'  (MPSSessionName "{clean_user}")\r\n'
        '  (ISPCBBASICLICENSE "false"))\r\n'
    )


def write_opj_file(stem: str, remote_dir: str, local_path: Path | str, *, session_user: str = "Administrator") -> Path:
    """Write a UTF-8 Capture 17.2 ``.opj`` file on Host A ready for ``push_remote_file()``."""
    target = Path(local_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = make_opj_text(stem, remote_dir, session_user=session_user)
    target.write_bytes(text.encode("utf-8"))
    return target
