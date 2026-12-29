# -*- coding: utf-8 -*-
"""Semantic Schema v2 Design Diff & Allegro Netlist parser/diff (pure stdlib).

Zero Capture/Core/AirBridge dependencies. Runs entirely locally on Host A:
  1. ``diff_design_reports(before, after)`` — semantic diff for Schema v2
     ``inspect_design`` JSON reports (both ``recon`` and ``page`` modes),
     including ``DbId`` drift tracking and pin-to-net changes.
  2. ``parse_pstxnet`` / ``parse_pstxprt`` / ``parse_pstchip`` — parsers for
     Cadence SPB 17.2 ``pstswp.exe -pst`` Allegro netlist files (with
     UTF-8 strict -> ``gb18030`` fallback for legacy Chinese net/value names).
  3. ``diff_netlists(before, after)`` — semantic diff across netlists
     (added/removed/changed nets, pin bindings, parts, sections, ``INS`` IDs,
     and primitive definitions).
  4. ``render_diff_markdown(diff, ...)`` — concise human-readable Markdown
     review report for PRs and engineering sign-off.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence


_INS_ID_RE = re.compile(r":INS(\d+)@", re.IGNORECASE)
_NODE_NAME_RE = re.compile(r"^NODE_NAME\s+(\S+)\s+(\S+)\s*$")
_SECTION_NUM_RE = re.compile(r"^SECTION_NUMBER\s+(\S+)\s*$")
_QUOTED_FIRST_RE = re.compile(r"^\s*'((?:''|[^'])*)'")
_PART_HEADER_RE = re.compile(r"^\s*(\S+)\s+'((?:''|[^'])*)'\s*:?;?\s*$")
_PRIMITIVE_RE = re.compile(r"^\s*primitive\s+'((?:''|[^'])*)'\s*;\s*$", re.IGNORECASE)
_PIN_ENTRY_RE = re.compile(r"^\s*'((?:''|[^'])*)'\s*:\s*$")
_KV_ASSIGN_RE = re.compile(r"^\s*([A-Z0-9_]+)\s*=\s*'((?:''|[^'])*)'\s*[,;]?\s*$")
_NETLOG_ERR_RE = re.compile(r"\bERROR\s*\(", re.IGNORECASE)
_NETLOG_WARN_RE = re.compile(r"\bWARNING\s*\(", re.IGNORECASE)


def read_text_auto(path: str | Path) -> str:
    """Read text preferring UTF-8 (with optional BOM), falling back to GB18030."""
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _extract_ins_id(path_line: str) -> str:
    m = _INS_ID_RE.search(path_line)
    return m.group(1) if m else ""


def _unescape_cadence_quote(val: str) -> str:
    return val.replace("''", "'")


def parse_pstxnet(text: str) -> dict[str, Any]:
    """Parse Cadence SPB 17.2 ``pstxnet.dat`` (EXPANDEDNETLIST) into structured JSON."""
    lines = text.splitlines()
    nets: dict[str, list[dict[str, str]]] = {}
    current_net: Optional[str] = None
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped == "NET_NAME":
            current_net = None
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n:
                mq = _QUOTED_FIRST_RE.match(lines[j])
                if mq:
                    current_net = _unescape_cadence_quote(mq.group(1))
                    nets.setdefault(current_net, [])
                i = j + 1
                continue
        elif stripped.startswith("NODE_NAME") and current_net is not None:
            mn = _NODE_NAME_RE.match(stripped)
            if mn:
                ref, pin = mn.group(1), mn.group(2)
                ins_id = ""
                pin_name = ""
                j = i + 1
                while j < n:
                    s2 = lines[j].strip()
                    if not s2:
                        j += 1
                        continue
                    if s2 == "NET_NAME" or s2.startswith("NODE_NAME"):
                        break
                    if s2.startswith("'@"):
                        ins_id = _extract_ins_id(s2)
                        j += 1
                        continue
                    if s2.startswith("'") and s2.endswith("':;"):
                        pin_name = _unescape_cadence_quote(s2[1:-3])
                        j += 1
                        break
                    j += 1
                nets[current_net].append(
                    {
                        "ref": ref,
                        "pin": pin,
                        "pin_name": pin_name,
                        "ins_id": ins_id,
                    }
                )
                i = j
                continue
        i += 1

    # Normalize node ordering per net for deterministic diffing.
    total_nodes = 0
    normalized_nets: dict[str, list[dict[str, str]]] = {}
    for net_name in sorted(nets.keys()):
        nodes = sorted(
            nets[net_name],
            key=lambda x: (x["ref"], x["pin"], x["pin_name"], x["ins_id"]),
        )
        normalized_nets[net_name] = nodes
        total_nodes += len(nodes)

    return {
        "file_type": "EXPANDEDNETLIST",
        "net_count": len(normalized_nets),
        "node_count": total_nodes,
        "nets": normalized_nets,
    }


def parse_pstxprt(text: str) -> dict[str, Any]:
    """Parse Cadence SPB 17.2 ``pstxprt.dat`` (EXPANDEDPARTLIST) into structured JSON."""
    lines = text.splitlines()
    directives: dict[str, str] = {}
    parts: dict[str, dict[str, Any]] = {}
    in_directives = False
    current_ref: Optional[str] = None
    current_sec: Optional[dict[str, Any]] = None
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()
        if stripped == "DIRECTIVES":
            in_directives = True
            i += 1
            continue
        if in_directives:
            if stripped.startswith("END_DIRECTIVES"):
                in_directives = False
            else:
                mk = _KV_ASSIGN_RE.match(stripped)
                if mk:
                    directives[mk.group(1)] = _unescape_cadence_quote(mk.group(2))
            i += 1
            continue

        if stripped == "PART_NAME":
            current_sec = None
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n:
                mp = _PART_HEADER_RE.match(lines[j])
                if mp:
                    current_ref = mp.group(1)
                    device = _unescape_cadence_quote(mp.group(2))
                    parts[current_ref] = {"device": device, "sections": []}
                i = j + 1
                continue
        elif stripped.startswith("SECTION_NUMBER") and current_ref is not None:
            ms = _SECTION_NUM_RE.match(stripped)
            if ms:
                current_sec = {
                    "section_number": ms.group(1),
                    "ins_id": "",
                    "section": "",
                    "prim_file": "",
                    "props": {},
                }
                parts[current_ref]["sections"].append(current_sec)
        elif current_sec is not None:
            if stripped.startswith("'@"):
                ins = _extract_ins_id(stripped)
                if ins:
                    current_sec["ins_id"] = ins
            else:
                mk = _KV_ASSIGN_RE.match(stripped)
                if mk:
                    key, val = mk.group(1), _unescape_cadence_quote(mk.group(2))
                    if key == "SECTION":
                        current_sec["section"] = val
                    elif key == "PRIM_FILE":
                        current_sec["prim_file"] = val
                    elif key not in ("C_PATH", "P_PATH"):
                        current_sec["props"][key] = val
        i += 1

    section_count = 0
    norm_parts: dict[str, dict[str, Any]] = {}
    for ref in sorted(parts.keys()):
        secs = sorted(
            parts[ref]["sections"],
            key=lambda s: (s["section_number"], s["section"], s["ins_id"]),
        )
        section_count += len(secs)
        norm_parts[ref] = {"device": parts[ref]["device"], "sections": secs}

    return {
        "file_type": "EXPANDEDPARTLIST",
        "directives": directives,
        "part_count": len(norm_parts),
        "section_count": section_count,
        "parts": norm_parts,
    }


def parse_pstchip(text: str) -> dict[str, Any]:
    """Parse Cadence SPB 17.2 ``pstchip.dat`` (LIBRARY_PARTS) into structured JSON."""
    primitives: dict[str, dict[str, Any]] = {}
    current_prim: Optional[str] = None
    section = ""
    current_pin: Optional[dict[str, str]] = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("{"):
            continue
        mp = _PRIMITIVE_RE.match(stripped)
        if mp:
            current_prim = _unescape_cadence_quote(mp.group(1))
            primitives[current_prim] = {"pins": [], "body": {}}
            section = ""
            current_pin = None
            continue
        if current_prim is None:
            continue
        if stripped == "end_primitive;":
            current_prim = None
            section = ""
            current_pin = None
            continue
        if stripped == "pin":
            section = "pin"
            current_pin = None
            continue
        if stripped == "end_pin;":
            section = ""
            current_pin = None
            continue
        if stripped == "body":
            section = "body"
            current_pin = None
            continue
        if stripped == "end_body;":
            section = ""
            continue
        if section == "pin":
            mpn = _PIN_ENTRY_RE.match(stripped)
            if mpn:
                current_pin = {"name": _unescape_cadence_quote(mpn.group(1))}
                primitives[current_prim]["pins"].append(current_pin)
                continue
            if current_pin is not None:
                mk = _KV_ASSIGN_RE.match(stripped)
                if mk:
                    current_pin[mk.group(1).lower()] = _unescape_cadence_quote(mk.group(2))
        elif section == "body":
            mk = _KV_ASSIGN_RE.match(stripped)
            if mk:
                primitives[current_prim]["body"][mk.group(1)] = _unescape_cadence_quote(mk.group(2))

    return {
        "file_type": "LIBRARY_PARTS",
        "primitive_count": len(primitives),
        "primitives": dict(sorted(primitives.items())),
    }


def summarize_netlist_log(text: str) -> dict[str, int]:
    """Count ``ERROR(...)`` and ``WARNING(...)`` lines in ``netlist.log``."""
    return {
        "error_count": sum(1 for line in text.splitlines() if _NETLOG_ERR_RE.search(line)),
        "warning_count": sum(1 for line in text.splitlines() if _NETLOG_WARN_RE.search(line)),
    }


def load_allegro_netlist_dir(netlist_dir: str | Path) -> dict[str, Any]:
    """Load ``pstxnet.dat``, ``pstxprt.dat``, optional ``pstchip.dat`` and ``netlist.log``."""
    root = Path(netlist_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Netlist directory does not exist: {root}")
    xnet_path = root / "pstxnet.dat"
    xprt_path = root / "pstxprt.dat"
    if not xnet_path.is_file():
        raise FileNotFoundError(f"Missing pstxnet.dat in {root}")
    if not xprt_path.is_file():
        raise FileNotFoundError(f"Missing pstxprt.dat in {root}")

    result: dict[str, Any] = {
        "dir": str(root),
        "pstxnet": parse_pstxnet(read_text_auto(xnet_path)),
        "pstxprt": parse_pstxprt(read_text_auto(xprt_path)),
        "pstchip": None,
        "netlist_log": None,
    }
    chip_path = root / "pstchip.dat"
    if chip_path.is_file():
        result["pstchip"] = parse_pstchip(read_text_auto(chip_path))
    log_path = root / "netlist.log"
    if log_path.is_file():
        result["netlist_log"] = summarize_netlist_log(read_text_auto(log_path))
    return result


def diff_netlists(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute a semantic diff between two loaded Allegro netlists."""
    b_nets = (before.get("pstxnet") or {}).get("nets") or {}
    a_nets = (after.get("pstxnet") or {}).get("nets") or {}

    added_nets = sorted(set(a_nets) - set(b_nets))
    removed_nets = sorted(set(b_nets) - set(a_nets))
    changed_nets: list[dict[str, Any]] = []
    dbid_changed_refs: set[str] = set()

    for net in sorted(set(a_nets) & set(b_nets)):
        b_map = {(n["ref"], n["pin"]): n for n in b_nets[net]}
        a_map = {(n["ref"], n["pin"]): n for n in a_nets[net]}
        added_nodes = [a_map[k] for k in sorted(set(a_map) - set(b_map))]
        removed_nodes = [b_map[k] for k in sorted(set(b_map) - set(a_map))]
        pin_name_changes: list[dict[str, str]] = []
        for k in sorted(set(a_map) & set(b_map)):
            if a_map[k]["pin_name"] != b_map[k]["pin_name"]:
                pin_name_changes.append(
                    {
                        "ref": k[0],
                        "pin": k[1],
                        "before": b_map[k]["pin_name"],
                        "after": a_map[k]["pin_name"],
                    }
                )
            if b_map[k]["ins_id"] and a_map[k]["ins_id"] and b_map[k]["ins_id"] != a_map[k]["ins_id"]:
                dbid_changed_refs.add(k[0])
        if added_nodes or removed_nodes or pin_name_changes:
            changed_nets.append(
                {
                    "net": net,
                    "added_nodes": added_nodes,
                    "removed_nodes": removed_nodes,
                    "pin_name_changes": pin_name_changes,
                }
            )

    b_parts = (before.get("pstxprt") or {}).get("parts") or {}
    a_parts = (after.get("pstxprt") or {}).get("parts") or {}
    added_parts = sorted(set(a_parts) - set(b_parts))
    removed_parts = sorted(set(b_parts) - set(a_parts))
    changed_parts: list[dict[str, Any]] = []
    for ref in sorted(set(a_parts) & set(b_parts)):
        bp = b_parts[ref]
        ap = a_parts[ref]
        changes: dict[str, Any] = {}
        if bp.get("device") != ap.get("device"):
            changes["device"] = {"before": bp.get("device"), "after": ap.get("device")}
        b_secs = bp.get("sections") or []
        a_secs = ap.get("sections") or []
        if len(b_secs) != len(a_secs):
            changes["section_count"] = {"before": len(b_secs), "after": len(a_secs)}
        b_ids = sorted(s.get("ins_id", "") for s in b_secs if s.get("ins_id"))
        a_ids = sorted(s.get("ins_id", "") for s in a_secs if s.get("ins_id"))
        if b_ids != a_ids:
            changes["ins_ids"] = {"before": b_ids, "after": a_ids}
            dbid_changed_refs.add(ref)
        b_props = {s.get("section_number"): s.get("props") or {} for s in b_secs}
        a_props = {s.get("section_number"): s.get("props") or {} for s in a_secs}
        if b_props != a_props:
            changes["props"] = {"before": b_props, "after": a_props}
        if changes:
            changed_parts.append({"ref": ref, "changes": changes})

    added_prims: list[str] = []
    removed_prims: list[str] = []
    changed_prims: list[dict[str, Any]] = []
    b_chip = before.get("pstchip")
    a_chip = after.get("pstchip")
    if isinstance(b_chip, Mapping) and isinstance(a_chip, Mapping):
        bp_map = b_chip.get("primitives") or {}
        ap_map = a_chip.get("primitives") or {}
        added_prims = sorted(set(ap_map) - set(bp_map))
        removed_prims = sorted(set(bp_map) - set(ap_map))
        for prim in sorted(set(ap_map) & set(bp_map)):
            if bp_map[prim] != ap_map[prim]:
                changed_prims.append(
                    {
                        "primitive": prim,
                        "before_pin_count": len(bp_map[prim].get("pins") or ()),
                        "after_pin_count": len(ap_map[prim].get("pins") or ()),
                        "body_changed": bp_map[prim].get("body") != ap_map[prim].get("body"),
                    }
                )

    has_device_change = any("device" in p["changes"] for p in changed_parts)
    has_section_change = any("section_count" in p["changes"] for p in changed_parts)
    has_breaking = bool(
        removed_nets
        or removed_parts
        or changed_nets
        or has_device_change
        or has_section_change
        or removed_prims
    )
    return {
        "kind": "allegro_netlist_diff",
        "before_dir": str(before.get("dir") or ""),
        "after_dir": str(after.get("dir") or ""),
        "has_breaking_changes": has_breaking,
        "dbid_changed_refs": sorted(dbid_changed_refs),
        "summary": {
            "before_net_count": int((before.get("pstxnet") or {}).get("net_count") or len(b_nets)),
            "after_net_count": int((after.get("pstxnet") or {}).get("net_count") or len(a_nets)),
            "added_nets": len(added_nets),
            "removed_nets": len(removed_nets),
            "changed_nets": len(changed_nets),
            "before_part_count": int((before.get("pstxprt") or {}).get("part_count") or len(b_parts)),
            "after_part_count": int((after.get("pstxprt") or {}).get("part_count") or len(a_parts)),
            "added_parts": len(added_parts),
            "removed_parts": len(removed_parts),
            "changed_parts": len(changed_parts),
            "added_primitives": len(added_prims),
            "removed_primitives": len(removed_prims),
            "changed_primitives": len(changed_prims),
            "dbid_changed_refs": len(dbid_changed_refs),
        },
        "added_nets": added_nets,
        "removed_nets": removed_nets,
        "changed_nets": changed_nets,
        "added_parts": added_parts,
        "removed_parts": removed_parts,
        "changed_parts": changed_parts,
        "added_primitives": added_prims,
        "removed_primitives": removed_prims,
        "changed_primitives": changed_prims,
    }


def _page_key(obj: Mapping[str, Any]) -> tuple[str, str]:
    return (str(obj.get("schematic") or ""), str(obj.get("page") or ""))


def _part_key(obj: Mapping[str, Any], counts: Mapping[tuple[str, str, str], int]) -> tuple[str, str, str, str]:
    sch = str(obj.get("schematic") or "")
    pg = str(obj.get("page") or "")
    ref = str(obj.get("ref") or "")
    sec = str(obj.get("section_index") or "") if counts.get((sch, pg, ref), 0) > 1 or obj.get("section_index") else ""
    return (sch, pg, ref, sec)


def _index_named_items(items: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str, str], int]:
    counts: dict[tuple[str, str, str], int] = defaultdict(int)
    for item in items:
        if isinstance(item, Mapping):
            key = (str(item.get("schematic") or ""), str(item.get("page") or ""), str(item.get("name") or ""))
            counts[key] += 1
    return dict(counts)


def _diff_named_bucket(
    before_items: Sequence[Mapping[str, Any]],
    after_items: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    b_idx = _index_named_items(before_items)
    a_idx = _index_named_items(after_items)
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    count_changed: list[dict[str, Any]] = []
    for k in sorted(set(a_idx) | set(b_idx)):
        bc = b_idx.get(k, 0)
        ac = a_idx.get(k, 0)
        if bc == 0 and ac > 0:
            added.append({"schematic": k[0], "page": k[1], "name": k[2], "count": ac})
        elif ac == 0 and bc > 0:
            removed.append({"schematic": k[0], "page": k[1], "name": k[2], "count": bc})
        elif bc != ac:
            count_changed.append({"schematic": k[0], "page": k[1], "name": k[2], "before": bc, "after": ac})
    return {"added": added, "removed": removed, "count_changed": count_changed}


def diff_design_reports(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute a semantic diff between two Schema v2 ``inspect_design`` JSON reports."""
    b_pages = {_page_key(p): p for p in (before.get("pages") or ()) if isinstance(p, Mapping)}
    a_pages = {_page_key(p): p for p in (after.get("pages") or ()) if isinstance(p, Mapping)}

    page_fields = (
        "parts",
        "pins",
        "wires",
        "globals",
        "offpages",
        "ports",
        "buses",
        "aliases",
        "hierarchical_blocks",
        "off_grid_10_parts",
    )
    added_pages = [{"schematic": k[0], "page": k[1]} for k in sorted(set(a_pages) - set(b_pages))]
    removed_pages = [{"schematic": k[0], "page": k[1]} for k in sorted(set(b_pages) - set(a_pages))]
    changed_pages: list[dict[str, Any]] = []
    for k in sorted(set(a_pages) & set(b_pages)):
        deltas: dict[str, dict[str, Any]] = {}
        for f in page_fields:
            bv = b_pages[k].get(f)
            av = a_pages[k].get(f)
            if bv != av:
                deltas[f] = {"before": bv, "after": av}
        if deltas:
            changed_pages.append({"schematic": k[0], "page": k[1], "deltas": deltas})

    # Part-level diff (present in page-mode reports)
    b_parts_raw = [p for p in (before.get("parts") or ()) if isinstance(p, Mapping)]
    a_parts_raw = [p for p in (after.get("parts") or ()) if isinstance(p, Mapping)]
    ref_counts: dict[tuple[str, str, str], int] = defaultdict(int)
    for p in b_parts_raw:
        ref_counts[(str(p.get("schematic") or ""), str(p.get("page") or ""), str(p.get("ref") or ""))] += 1
    a_ref_counts: dict[tuple[str, str, str], int] = defaultdict(int)
    for p in a_parts_raw:
        a_ref_counts[(str(p.get("schematic") or ""), str(p.get("page") or ""), str(p.get("ref") or ""))] += 1
    merged_counts = {
        k: max(ref_counts.get(k, 0), a_ref_counts.get(k, 0))
        for k in set(ref_counts) | set(a_ref_counts)
    }
    b_parts = {_part_key(p, merged_counts): p for p in b_parts_raw}
    a_parts = {_part_key(p, merged_counts): p for p in a_parts_raw}

    def _fmt_part_id(k: tuple[str, str, str, str]) -> dict[str, str]:
        return {"schematic": k[0], "page": k[1], "ref": k[2], "section_index": k[3]}

    added_parts = [_fmt_part_id(k) | {"value": str(a_parts[k].get("value") or "")} for k in sorted(set(a_parts) - set(b_parts))]
    removed_parts = [_fmt_part_id(k) | {"value": str(b_parts[k].get("value") or "")} for k in sorted(set(b_parts) - set(a_parts))]
    changed_parts: list[dict[str, Any]] = []
    dbid_changed_refs: set[str] = set()
    part_compare_fields = ("value", "footprint", "package", "source_lib", "x", "y", "rotation", "db_id", "dbid")
    for k in sorted(set(a_parts) & set(b_parts)):
        bp = b_parts[k]
        ap = a_parts[k]
        changes: dict[str, dict[str, Any]] = {}
        for f in part_compare_fields:
            if f in bp or f in ap:
                if bp.get(f) != ap.get(f):
                    changes[f] = {"before": bp.get(f), "after": ap.get(f)}
                    if f in ("db_id", "dbid"):
                        dbid_changed_refs.add(k[2])
        if changes:
            changed_parts.append(_fmt_part_id(k) | {"changes": changes})

    # Pin-to-net diff (present in page-mode reports)
    def _pin_key(p: Mapping[str, Any]) -> tuple[str, str, str, str]:
        pin_id = str(p.get("pin_number") or p.get("pin_name") or "")
        return (str(p.get("schematic") or ""), str(p.get("page") or ""), str(p.get("ref") or ""), pin_id)

    b_pins = {_pin_key(p): p for p in (before.get("pins") or ()) if isinstance(p, Mapping)}
    a_pins = {_pin_key(p): p for p in (after.get("pins") or ()) if isinstance(p, Mapping)}
    changed_pins: list[dict[str, Any]] = []
    for k in sorted(set(a_pins) & set(b_pins)):
        bp = b_pins[k]
        ap = a_pins[k]
        pchanges: dict[str, dict[str, Any]] = {}
        for f in ("net", "is_nc", "is_visible", "is_power_hidden"):
            if bp.get(f) != ap.get(f):
                pchanges[f] = {"before": bp.get(f), "after": ap.get(f)}
        if pchanges:
            changed_pins.append(
                {"schematic": k[0], "page": k[1], "ref": k[2], "pin": k[3], "changes": pchanges}
            )
    added_pins = [
        {"schematic": k[0], "page": k[1], "ref": k[2], "pin": k[3], "net": str(a_pins[k].get("net") or "")}
        for k in sorted(set(a_pins) - set(b_pins))
    ]
    removed_pins = [
        {"schematic": k[0], "page": k[1], "ref": k[2], "pin": k[3], "net": str(b_pins[k].get("net") or "")}
        for k in sorted(set(b_pins) - set(a_pins))
    ]

    connectivity_diffs: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for bucket in ("nets", "globals", "offpages", "ports", "aliases"):
        b_list = [x for x in (before.get(bucket) or ()) if isinstance(x, Mapping)]
        a_list = [x for x in (after.get(bucket) or ()) if isinstance(x, Mapping)]
        if b_list or a_list:
            connectivity_diffs[bucket] = _diff_named_bucket(b_list, a_list)

    # Recon-level rollups
    rollup_changes: dict[str, dict[str, Any]] = {}
    rollup_paths = (
        ("page_count", ("page_count",)),
        ("cache_total", ("design_cache", "cache_total")),
        ("same_refdes_multi_page_count", ("multipart", "same_refdes_multi_page_count")),
        ("invisible_power_pin_count", ("multipart", "invisible_power_pin_count")),
        ("off_grid_10_part_count", ("anomalies", "off_grid_10_part_count")),
        ("offpage_count", ("connectivity_primitives", "offpage_count")),
        ("global_count", ("connectivity_primitives", "global_count")),
        ("port_count", ("connectivity_primitives", "port_count")),
        ("alias_count", ("connectivity_primitives", "alias_count")),
    )

    def _dig(doc: Mapping[str, Any], path: tuple[str, ...]) -> Any:
        cur: Any = doc
        for key in path:
            if not isinstance(cur, Mapping) or key not in cur:
                return None
            cur = cur[key]
        return cur

    for label, path in rollup_paths:
        bv = _dig(before, path)
        av = _dig(after, path)
        if bv is not None or av is not None:
            if bv != av:
                rollup_changes[label] = {"before": bv, "after": av}

    has_net_change = any(
        d["added"] or d["removed"] or d["count_changed"] for d in connectivity_diffs.values()
    )
    has_pin_net_change = any("net" in p["changes"] or "is_nc" in p["changes"] for p in changed_pins)
    has_part_breaking = any(
        any(f in p["changes"] for f in ("footprint", "package", "db_id", "dbid"))
        for p in changed_parts
    )
    has_breaking = bool(
        removed_pages
        or removed_parts
        or removed_pins
        or has_pin_net_change
        or has_part_breaking
        or has_net_change
        or dbid_changed_refs
    )

    return {
        "kind": "schema_v2_design_diff",
        "before_path": str(before.get("path") or ""),
        "after_path": str(after.get("path") or ""),
        "has_breaking_changes": has_breaking,
        "dbid_changed_refs": sorted(dbid_changed_refs),
        "summary": {
            "added_pages": len(added_pages),
            "removed_pages": len(removed_pages),
            "changed_pages": len(changed_pages),
            "added_parts": len(added_parts),
            "removed_parts": len(removed_parts),
            "changed_parts": len(changed_parts),
            "added_pins": len(added_pins),
            "removed_pins": len(removed_pins),
            "changed_pins": len(changed_pins),
            "dbid_changed_refs": len(dbid_changed_refs),
            "rollup_changes": len(rollup_changes),
        },
        "rollup_changes": rollup_changes,
        "added_pages": added_pages,
        "removed_pages": removed_pages,
        "changed_pages": changed_pages,
        "added_parts": added_parts,
        "removed_parts": removed_parts,
        "changed_parts": changed_parts,
        "added_pins": added_pins,
        "removed_pins": removed_pins,
        "changed_pins": changed_pins,
        "connectivity": connectivity_diffs,
    }


def _bounded(items: Sequence[Any], limit: int) -> tuple[list[Any], int]:
    if len(items) <= limit:
        return list(items), 0
    return list(items[:limit]), len(items) - limit


def render_diff_markdown(
    diff: Mapping[str, Any],
    *,
    title: Optional[str] = None,
    max_items: int = 50,
) -> str:
    """Render a semantic design or Allegro netlist diff as concise Markdown."""
    kind = str(diff.get("kind") or "diff")
    heading = title or (
        "Allegro Netlist Diff Report" if kind == "allegro_netlist_diff" else "Schema v2 Design Diff Report"
    )
    lines: list[str] = [f"# {heading}", ""]
    breaking = bool(diff.get("has_breaking_changes"))
    lines.append(f"- **Status**: {'BREAKING CHANGES DETECTED' if breaking else 'No breaking changes'}")
    dbid_refs = diff.get("dbid_changed_refs") or []
    if dbid_refs:
        shown, more = _bounded(dbid_refs, max_items)
        suffix = f" ... (+{more} more)" if more else ""
        lines.append(f"- **DbId / INS ID Changed Refs ({len(dbid_refs)})**: `{', '.join(shown)}`{suffix}")
    lines.append("")

    summary = diff.get("summary") or {}
    if summary:
        lines.extend(["## Summary", "", "| Metric | Count |", "| --- | ---: |"])
        for k, v in summary.items():
            lines.append(f"| `{k}` | {v} |")
        lines.append("")

    if kind == "allegro_netlist_diff":
        for label, key in (
            ("Added Nets", "added_nets"),
            ("Removed Nets", "removed_nets"),
            ("Added Parts", "added_parts"),
            ("Removed Parts", "removed_parts"),
        ):
            items = diff.get(key) or []
            if items:
                shown, more = _bounded(items, max_items)
                lines.append(f"## {label} ({len(items)})")
                lines.append("")
                for item in shown:
                    lines.append(f"- `{item}`")
                if more:
                    lines.append(f"- ... (+{more} more)")
                lines.append("")
        cn = diff.get("changed_nets") or []
        if cn:
            shown, more = _bounded(cn, max_items)
            lines.extend([f"## Changed Nets ({len(cn)})", ""])
            for entry in shown:
                add_s = ", ".join(f"{x['ref']}.{x['pin']}" for x in entry.get("added_nodes") or ())
                rem_s = ", ".join(f"{x['ref']}.{x['pin']}" for x in entry.get("removed_nodes") or ())
                parts_txt = []
                if add_s:
                    parts_txt.append(f"+[{add_s}]")
                if rem_s:
                    parts_txt.append(f"-[{rem_s}]")
                if entry.get("pin_name_changes"):
                    parts_txt.append(f"pin_names={len(entry['pin_name_changes'])}")
                lines.append(f"- `{entry['net']}`: {'; '.join(parts_txt)}")
            if more:
                lines.append(f"- ... (+{more} more)")
            lines.append("")
        cp = diff.get("changed_parts") or []
        if cp:
            shown, more = _bounded(cp, max_items)
            lines.extend([f"## Changed Parts ({len(cp)})", ""])
            for entry in shown:
                lines.append(f"- `{entry['ref']}`: `{json.dumps(entry['changes'], ensure_ascii=False)}`")
            if more:
                lines.append(f"- ... (+{more} more)")
            lines.append("")
    else:
        rc = diff.get("rollup_changes") or {}
        if rc:
            lines.extend(["## Rollup Changes", "", "| Field | Before | After |", "| --- | ---: | ---: |"])
            for k, v in rc.items():
                lines.append(f"| `{k}` | {v['before']} | {v['after']} |")
            lines.append("")
        for label, key in (
            ("Added Pages", "added_pages"),
            ("Removed Pages", "removed_pages"),
        ):
            items = diff.get(key) or []
            if items:
                shown, more = _bounded(items, max_items)
                lines.extend([f"## {label} ({len(items)})", ""])
                for p in shown:
                    lines.append(f"- `{p['schematic']}` / `{p['page']}`")
                if more:
                    lines.append(f"- ... (+{more} more)")
                lines.append("")
        cpg = diff.get("changed_pages") or []
        if cpg:
            shown, more = _bounded(cpg, max_items)
            lines.extend([f"## Changed Pages ({len(cpg)})", ""])
            for p in shown:
                lines.append(f"- `{p['schematic']}` / `{p['page']}`: `{json.dumps(p['deltas'], ensure_ascii=False)}`")
            if more:
                lines.append(f"- ... (+{more} more)")
            lines.append("")
        cparts = diff.get("changed_parts") or []
        if cparts:
            shown, more = _bounded(cparts, max_items)
            lines.extend([f"## Changed Parts ({len(cparts)})", ""])
            for p in shown:
                sec = f" (sec {p['section_index']})" if p.get("section_index") else ""
                lines.append(f"- `{p['ref']}{sec}` on `{p['page']}`: `{json.dumps(p['changes'], ensure_ascii=False)}`")
            if more:
                lines.append(f"- ... (+{more} more)")
            lines.append("")
        cpins = diff.get("changed_pins") or []
        if cpins:
            shown, more = _bounded(cpins, max_items)
            lines.extend([f"## Changed Pins ({len(cpins)})", ""])
            for p in shown:
                lines.append(f"- `{p['ref']}.{p['pin']}` on `{p['page']}`: `{json.dumps(p['changes'], ensure_ascii=False)}`")
            if more:
                lines.append(f"- ... (+{more} more)")
            lines.append("")
        conn = diff.get("connectivity") or {}
        for bucket, delta in conn.items():
            if delta.get("added") or delta.get("removed") or delta.get("count_changed"):
                lines.append(
                    f"## Connectivity: `{bucket}` "
                    f"(+{len(delta['added'])} / -{len(delta['removed'])} / ~{len(delta['count_changed'])})"
                )
                lines.append("")

    return "\n".join(lines).rstrip() + "\n"
