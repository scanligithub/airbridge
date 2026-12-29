"""Verify that required Python modules are present in a PyInstaller EXE.

This inspects the executable's CArchive and embedded PYZ TOC without launching
the GUI or executing the frozen application.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PyInstaller.archive.readers import pkg_archive_contents


REQUIRED_MODULES = (
    "build_identity",
    "rfs_engine",
    "artifact_download",
    "artifact_upload",
    "artifact_staging",
    "serial_worker",
    "http_api",
    "airbridge_ui",
    "airbridge_gui",
    "airbridge_app",
    "shutdown_coordinator",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", required=True, type=Path, help="Path to frozen AirBridge.exe")
    args = parser.parse_args(argv)

    if not args.exe.is_file():
        parser.error(f"EXE does not exist: {args.exe}")

    try:
        contents = set(pkg_archive_contents(str(args.exe), recursive=True))
    except Exception as exc:
        print(f"Failed to inspect PyInstaller archive: {exc}", file=sys.stderr)
        return 2

    missing = [name for name in REQUIRED_MODULES if name not in contents]
    for name in REQUIRED_MODULES:
        status = "FOUND" if name in contents else "MISSING"
        print(f"{status}: {name}")

    if missing:
        print(
            "Frozen executable is missing required modules: " + ", ".join(missing),
            file=sys.stderr,
        )
        return 1

    print("All required AirBridge modules are present in the frozen archive.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
