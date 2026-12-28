# -*- coding: utf-8 -*-
"""Standalone read-only Win32 modal dialog probe for OrCAD Capture processes.

Strictly Skill-owned: does NOT import ``process_supervisor.py`` or any other
AirBridge internal module. Never clicks, closes, or terminates windows or
processes; only reads visible ``#32770`` dialog titles and static text so
open/inspect workflows can fail fast instead of hanging until timeout.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from airbridge_client import call_with_rate_limit_backoff


DIALOG_KEYWORDS = (
    "save",
    "confirm",
    "choices",
    "product choices",
    "license",
    "missing library",
    "missing file",
    "migration",
    "overwrite",
    "read-only",
    "readonly",
    "locked",
    "warning",
    "error",
)

# Capture 17.2 may expose its benign About/splash window as class #32770 during
# startup even while the Tcl Bridge queue is healthy and responsive.
BENIGN_DIALOG_TITLES = frozenset({"about orcad capture"})


class CaptureDialogProbeError(RuntimeError):
    """Raised when the read-only Win32 dialog probe itself fails."""


class CaptureModalDialogDetected(CaptureDialogProbeError):
    """Raised when a blocking modal dialog is detected on a Capture PID."""

    def __init__(self, result: "DialogProbeResult", *, context: str = ""):
        self.result = result
        self.context = context
        summaries = [
            f"[{d.class_name}] {d.title!r}"
            + (f" ({' | '.join(d.static_texts[:3])})" if d.static_texts else "")
            for d in result.dialogs
        ]
        prefix = f" during {context}" if context else ""
        super().__init__(
            f"Blocking Capture modal dialog detected on PID {result.pid}{prefix}: "
            + "; ".join(summaries)
        )


@dataclass(frozen=True)
class ModalDialogInfo:
    hwnd: int
    title: str
    class_name: str
    static_texts: tuple[str, ...] = ()
    buttons: tuple[str, ...] = ()


@dataclass(frozen=True)
class DialogProbeResult:
    pid: int
    checked_at_utc: str
    dialogs: tuple[ModalDialogInfo, ...]

    @property
    def has_modal_dialog(self) -> bool:
        return len(self.dialogs) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "checked_at_utc": self.checked_at_utc,
            "has_modal_dialog": self.has_modal_dialog,
            "dialogs": [
                {
                    "hwnd": d.hwnd,
                    "title": d.title,
                    "class_name": d.class_name,
                    "static_texts": list(d.static_texts),
                    "buttons": list(d.buttons),
                }
                for d in self.dialogs
            ],
        }


def is_modal_dialog_window(class_name: str, title: str) -> bool:
    """Return True for blocking Win32 ``#32770`` dialogs or known blocking titles."""
    clean_title = str(title or "").strip().lower()
    if clean_title in BENIGN_DIALOG_TITLES:
        return False
    if str(class_name or "").strip() == "#32770":
        return True
    return any(kw in clean_title for kw in DIALOG_KEYWORDS)


def build_dialog_probe_command(pid: int) -> str:
    """Build a read-only PowerShell command enumerating visible dialogs for ``pid``."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"pid must be a positive integer, got {pid!r}")
    return (
        "$ErrorActionPreference='Stop'; "
        "$src = @'\n"
        "using System;\n"
        "using System.Collections.Generic;\n"
        "using System.Runtime.InteropServices;\n"
        "using System.Text;\n"
        "public static class AbCapDlgProbe {\n"
        "  public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);\n"
        "  [DllImport(\"user32.dll\")] public static extern bool EnumWindows(EnumProc cb, IntPtr lParam);\n"
        "  [DllImport(\"user32.dll\")] public static extern bool EnumChildWindows(IntPtr p, EnumProc cb, IntPtr lParam);\n"
        "  [DllImport(\"user32.dll\")] public static extern bool IsWindowVisible(IntPtr hWnd);\n"
        "  [DllImport(\"user32.dll\")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);\n"
        "  [DllImport(\"user32.dll\", CharSet=CharSet.Unicode)] public static extern int GetClassNameW(IntPtr hWnd, StringBuilder sb, int max);\n"
        "  [DllImport(\"user32.dll\", CharSet=CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder sb, int max);\n"
        "  public static List<Dictionary<string, object>> Scan(uint targetPid) {\n"
        "    var res = new List<Dictionary<string, object>>();\n"
        "    EnumWindows((hwnd, lp) => {\n"
        "      if (!IsWindowVisible(hwnd)) return true;\n"
        "      uint wp = 0; GetWindowThreadProcessId(hwnd, out wp);\n"
        "      if (wp != targetPid) return true;\n"
        "      var cb = new StringBuilder(256); GetClassNameW(hwnd, cb, 256);\n"
        "      var tb = new StringBuilder(512); GetWindowTextW(hwnd, tb, 512);\n"
        "      var cls = cb.ToString(); var title = tb.ToString();\n"
        "      var statics = new List<string>(); var buttons = new List<string>();\n"
        "      if (cls == \"#32770\") {\n"
        "        EnumChildWindows(hwnd, (ch, clp) => {\n"
        "          var ccb = new StringBuilder(128); GetClassNameW(ch, ccb, 128);\n"
        "          var ctb = new StringBuilder(1024); GetWindowTextW(ch, ctb, 1024);\n"
        "          var ccls = ccb.ToString(); var ctxt = ctb.ToString().Trim();\n"
        "          if (ctxt.Length > 0) {\n"
        "            if (ccls == \"Static\") statics.Add(ctxt);\n"
        "            else if (ccls == \"Button\") buttons.Add(ctxt);\n"
        "          }\n"
        "          return true;\n"
        "        }, IntPtr.Zero);\n"
        "      }\n"
        "      var d = new Dictionary<string, object>();\n"
        "      d[\"hwnd\"] = hwnd.ToInt64(); d[\"title\"] = title; d[\"class_name\"] = cls;\n"
        "      d[\"static_texts\"] = statics; d[\"buttons\"] = buttons;\n"
        "      res.Add(d); return true;\n"
        "    }, IntPtr.Zero);\n"
        "    return res;\n"
        "  }\n"
        "}\n"
        "'@; "
        "if (-not ('AbCapDlgProbe' -as [type])) { Add-Type -TypeDefinition $src }; "
        f"$wins = @([AbCapDlgProbe]::Scan([uint32]{pid})); "
        f"@{{ok=$true;pid={pid};windows=$wins}} | ConvertTo-Json -Depth 5 -Compress"
    )


def parse_dialog_probe_response(response: Mapping[str, Any], *, expected_pid: int) -> DialogProbeResult:
    if not response.get("success", False):
        raise CaptureDialogProbeError(f"Dialog probe failed: {response.get('error') or response}")
    res = response.get("result")
    stdout = ""
    if isinstance(res, Mapping):
        if int(res.get("exit_code", 0) or 0) != 0:
            raise CaptureDialogProbeError(
                f"Dialog probe exited {res.get('exit_code')}: {str(res.get('stderr') or '').strip()}"
            )
        stdout = str(res.get("stdout") or "")
    else:
        stdout = str(response.get("stdout") or "")
    data: Optional[dict[str, Any]] = None
    for line in reversed(stdout.strip().splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            data = json.loads(s)
            break
    if not isinstance(data, dict) or not data.get("ok"):
        raise CaptureDialogProbeError(f"Dialog probe returned invalid payload: {stdout[:200]!r}")
    dialogs: list[ModalDialogInfo] = []
    for win in data.get("windows") or ():
        if not isinstance(win, Mapping):
            continue
        cls = str(win.get("class_name") or "")
        title = str(win.get("title") or "")
        if not is_modal_dialog_window(cls, title):
            continue
        dialogs.append(
            ModalDialogInfo(
                hwnd=int(win.get("hwnd") or 0),
                title=title,
                class_name=cls,
                static_texts=tuple(str(x) for x in (win.get("static_texts") or ())),
                buttons=tuple(str(x) for x in (win.get("buttons") or ())),
            )
        )
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return DialogProbeResult(pid=int(expected_pid), checked_at_utc=now, dialogs=tuple(dialogs))


def inspect_capture_dialogs(
    adapter: Any,
    pid: int,
    *,
    timeout_seconds: int = 20,
) -> DialogProbeResult:
    """Run a read-only Win32 dialog scan against ``pid`` on Host B."""
    cmd = build_dialog_probe_command(pid)
    rid = str(uuid.uuid4())
    resp = call_with_rate_limit_backoff(
        lambda: adapter.shell_execute(
            cmd,
            shell="powershell",
            task_timeout_seconds=int(timeout_seconds),
            async_mode=False,
            request_id=rid,
        )
    )
    return parse_dialog_probe_response(resp, expected_pid=pid)


def raise_if_modal_dialog(
    adapter: Any,
    pid: int,
    *,
    context: str = "",
    timeout_seconds: int = 20,
) -> DialogProbeResult:
    """Probe ``pid`` and raise ``CaptureModalDialogDetected`` if blocked."""
    res = inspect_capture_dialogs(adapter, pid, timeout_seconds=timeout_seconds)
    if res.has_modal_dialog:
        raise CaptureModalDialogDetected(res, context=context)
    return res
