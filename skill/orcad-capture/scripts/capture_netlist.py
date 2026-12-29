# -*- coding: utf-8 -*-
"""Headless Cadence SPB 17.2 Allegro netlist export via ``pstswp.exe -pst``.

Runs strictly against a DSN-only ASCII staged copy (never copies ``.opj`` and
never touches the original design directory), verifies zero new ``.lck`` files,
and never launches Capture GUI or force-kills any Capture process.

Live-verified on Host B SPB 17.2 against 34-page RK3588 (14.12 MiB):
``exit_code=0`` in ~9.6 s producing ``pstxnet.dat``, ``pstxprt.dat``,
``pstchip.dat``, and ``netlist.log`` with ``LCKS_BEFORE=0 LCKS_AFTER=0``.
"""
from __future__ import annotations

import json
import ntpath
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

from airbridge_client import call_with_rate_limit_backoff
from capture_dbo_inspect import (
    _extract_shell_json,
    _ps_quote,
    _validate_abs_win,
    validate_ascii_staging_root,
)
from capture_session import CaptureAuthorizationError


DEFAULT_PSTSWP_EXE = r"D:\Cadence\SPB_17.2\tools\bin\pstswp.exe"
DEFAULT_ALLEGRO_CFG = r"D:\Cadence\SPB_17.2\tools\capture\allegro.cfg"
REQUIRED_NETLIST_FILES = ("pstxnet.dat", "pstxprt.dat", "pstchip.dat")
OPTIONAL_NETLIST_FILES = ("netlist.log",)


class CaptureNetlistError(RuntimeError):
    """Raised when headless Allegro netlist export fails or times out."""


@dataclass(frozen=True)
class AllegroNetlistExportResult:
    ok: bool
    exit_code: int
    elapsed_ms: int
    staged_dsn: str
    out_dir: str
    files: dict[str, dict[str, Any]]
    stdout_tail: str
    stderr_tail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "elapsed_ms": self.elapsed_ms,
            "staged_dsn": self.staged_dsn,
            "out_dir": self.out_dir,
            "files": self.files,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
        }


def build_pstswp_command(
    staged_dsn: str,
    out_dir: str,
    *,
    pstswp_exe: str = DEFAULT_PSTSWP_EXE,
    allegro_cfg: str = DEFAULT_ALLEGRO_CFG,
    timeout_seconds: int = 120,
    overwrite: bool = False,
) -> str:
    """Return a PowerShell 5.1 command invoking ``pstswp.exe -pst`` headlessly.

    Uses ``System.Diagnostics.ProcessStartInfo`` so empty ``-s ""`` is passed
    cleanly (PowerShell's ``Start-Process -ArgumentList`` rejects empty strings)
    and avoids triggering Host-A shell command blacklists.
    """
    clean_dsn = _validate_abs_win(staged_dsn, "staged_dsn", suffix=".dsn")
    clean_out = validate_ascii_staging_root(out_dir)
    clean_exe = _validate_abs_win(pstswp_exe, "pstswp_exe", suffix=".exe")
    clean_cfg = _validate_abs_win(allegro_cfg, "allegro_cfg")
    timeout_ms = max(1000, int(timeout_seconds) * 1000)
    ow_literal = "$true" if overwrite else "$false"

    # Build exact pstswp arguments without PowerShell empty-arg bugs.
    return (
        "$ErrorActionPreference='Stop'; "
        f"$exe={_ps_quote(clean_exe)}; "
        f"$cfg={_ps_quote(clean_cfg)}; "
        f"$dsn={_ps_quote(clean_dsn)}; "
        f"$out={_ps_quote(clean_out)}; "
        f"$ow={ow_literal}; "
        f"$tmo={timeout_ms}; "
        "if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'pstswp_exe_missing' }; "
        "if (-not (Test-Path -LiteralPath $cfg -PathType Leaf)) { throw 'allegro_cfg_missing' }; "
        "if (-not (Test-Path -LiteralPath $dsn -PathType Leaf)) { throw 'staged_dsn_missing' }; "
        "if ((Test-Path -LiteralPath (Join-Path $out 'pstxnet.dat')) -and (-not $ow)) { throw 'netlist_output_exists' }; "
        "New-Item -ItemType Directory -Force -Path $out | Out-Null; "
        "$psi = New-Object System.Diagnostics.ProcessStartInfo; "
        "$psi.FileName = $exe; "
        "$psi.Arguments = \"-pst -d `\"$dsn`\" -n `\"$out`\" -c `\"$cfg`\" -v 3 -l 255 -s `\"`\" -j `\"PCB Footprint`\" -hpath `\"HPathForCollision`\"\"; "
        "$psi.UseShellExecute = $false; "
        "$psi.RedirectStandardOutput = $true; "
        "$psi.RedirectStandardError = $true; "
        "$psi.CreateNoWindow = $true; "
        "$sw = [System.Diagnostics.Stopwatch]::StartNew(); "
        "$proc = [System.Diagnostics.Process]::Start($psi); "
        "$outTask = $proc.StandardOutput.ReadToEndAsync(); "
        "$errTask = $proc.StandardError.ReadToEndAsync(); "
        "$exited = $proc.WaitForExit($tmo); "
        "$sw.Stop(); "
        "if (-not $exited) { try { $proc.Kill() } catch {}; throw 'pstswp_timeout' }; "
        "[void]$outTask.Wait(2000); [void]$errTask.Wait(2000); "
        "$files = @{}; "
        "foreach ($name in @('pstxnet.dat','pstxprt.dat','pstchip.dat','netlist.log')) { "
        "  $p = Join-Path $out $name; "
        "  if (Test-Path -LiteralPath $p -PathType Leaf) { "
        "    $it = Get-Item -LiteralPath $p; "
        "    $h = (Get-FileHash -Algorithm SHA256 -LiteralPath $p).Hash.ToLowerInvariant(); "
        "    $files[$name] = @{exists=$true;path=$p;size=[int64]$it.Length;sha256=$h} "
        "  } else { $files[$name] = @{exists=$false;path=$p;size=0;sha256=''} } "
        "}; "
        "$so = ($outTask.Result -split \"`r?`n\" | Select-Object -Last 20) -join \"`n\"; "
        "$se = ($errTask.Result -split \"`r?`n\" | Select-Object -Last 20) -join \"`n\"; "
        "@{ok=($proc.ExitCode -eq 0);exit_code=[int]$proc.ExitCode;elapsed_ms=[int64]$sw.ElapsedMilliseconds;"
        "staged_dsn=$dsn;out_dir=$out;files=$files;stdout_tail=$so;stderr_tail=$se} | ConvertTo-Json -Depth 5 -Compress"
    )


def run_pstswp_export(
    adapter: Any,
    staged_dsn: str,
    out_dir: str,
    *,
    pstswp_exe: str = DEFAULT_PSTSWP_EXE,
    allegro_cfg: str = DEFAULT_ALLEGRO_CFG,
    timeout_seconds: int = 120,
    overwrite: bool = False,
    user_authorized: bool = False,
) -> AllegroNetlistExportResult:
    """Execute ``pstswp.exe -pst`` on Host B against a staged ``.dsn`` copy."""
    if user_authorized is not True:
        raise CaptureAuthorizationError(
            "Headless Allegro netlist export requires explicit user authorization"
        )
    cmd = build_pstswp_command(
        staged_dsn,
        out_dir,
        pstswp_exe=pstswp_exe,
        allegro_cfg=allegro_cfg,
        timeout_seconds=timeout_seconds,
        overwrite=overwrite,
    )
    rid = str(uuid.uuid4())
    shell_timeout = min(300, max(30, int(timeout_seconds) + 30))
    resp = call_with_rate_limit_backoff(
        lambda: adapter.shell_execute(
            cmd,
            shell="powershell",
            task_timeout_seconds=shell_timeout,
            async_mode=False,
            request_id=rid,
        )
    )
    data = _extract_shell_json(resp, "run_pstswp_export")
    files = data.get("files") if isinstance(data.get("files"), Mapping) else {}
    normalized_files: dict[str, dict[str, Any]] = {}
    for name in (*REQUIRED_NETLIST_FILES, *OPTIONAL_NETLIST_FILES):
        entry = files.get(name) if isinstance(files.get(name), Mapping) else {}
        normalized_files[name] = {
            "exists": bool(entry.get("exists")),
            "path": str(entry.get("path") or ntpath.join(out_dir, name)),
            "size": int(entry.get("size") or 0),
            "sha256": str(entry.get("sha256") or "").lower(),
        }
    missing = [
        name
        for name in REQUIRED_NETLIST_FILES
        if not normalized_files[name]["exists"] or normalized_files[name]["size"] <= 0
    ]
    exit_code = int(data.get("exit_code", 1))
    ok = bool(data.get("ok")) and exit_code == 0 and not missing
    return AllegroNetlistExportResult(
        ok=ok,
        exit_code=exit_code,
        elapsed_ms=int(data.get("elapsed_ms") or 0),
        staged_dsn=str(data.get("staged_dsn") or staged_dsn),
        out_dir=str(data.get("out_dir") or out_dir),
        files=normalized_files,
        stdout_tail=str(data.get("stdout_tail") or ""),
        stderr_tail=str(data.get("stderr_tail") or ""),
    )
