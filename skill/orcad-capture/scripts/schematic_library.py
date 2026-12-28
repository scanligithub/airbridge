# -*- coding: utf-8 -*-
"""Real OrCAD Capture symbol library loader backed by XMATIC DSN/OLB XML exports.

Extracts exact ``<Package>``, ``<GlobalSymbol>``, and ``<DefaultValues>`` nodes
from a real ``XMATIC_DSN2XML`` or ``XMATIC_OLB2XML`` export so AI-generated
schematics reuse authentic company graphics, pin shapes, and footprints.
"""
from __future__ import annotations

import copy
import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from schematic_ir import PinDef, SymbolDef
from xml_stream import iter_cache_elements


class SymbolLibraryError(ValueError):
    """Raised when a requested symbol cannot be found or parsed cleanly."""


@dataclass(frozen=True)
class CachedPackageEntry:
    name: str
    refdes_prefix: str
    pcb_footprint: str
    source_lib: str
    symbol_def: SymbolDef
    element: ET.Element


@dataclass(frozen=True)
class CachedGlobalEntry:
    name: str
    source_lib: str
    hotpt_x: int
    hotpt_y: int
    element: ET.Element


class CacheSymbolLibrary:
    """In-memory catalog of authentic Capture ``<Cache>`` symbols and defaults."""

    def __init__(
        self,
        packages: Mapping[str, CachedPackageEntry],
        global_symbols: Mapping[str, CachedGlobalEntry],
        default_values: Optional[ET.Element] = None,
    ) -> None:
        self._packages = dict(packages)
        self._globals = dict(global_symbols)
        self._default_values = copy.deepcopy(default_values) if default_values is not None else None

    @classmethod
    def from_xml(cls, xml_path: Path | str) -> "CacheSymbolLibrary":
        """Stream packages, global symbols, and DefaultValues safely (UTF-8/GB18030)."""
        path = Path(xml_path)
        if not path.is_file():
            raise SymbolLibraryError(f"XML symbol source not found: {path}")
        default_values: Optional[ET.Element] = None
        packages: dict[str, CachedPackageEntry] = {}
        global_symbols: dict[str, CachedGlobalEntry] = {}
        for kind, elem in iter_cache_elements(path):
            if kind == "DefaultValues":
                default_values = copy.deepcopy(elem)
            elif kind == "Package":
                entry = _parse_package(copy.deepcopy(elem))
                if entry is not None:
                    packages[entry.name] = entry
            elif kind == "GlobalSymbol":
                g_entry = _parse_global_symbol(copy.deepcopy(elem))
                if g_entry is not None:
                    global_symbols[g_entry.name] = g_entry
            elem.clear()
        return cls(packages, global_symbols, default_values)

    @property
    def package_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._packages.keys()))

    @property
    def global_symbol_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._globals.keys()))

    def has_package(self, name: str) -> bool:
        return name in self._packages

    def has_global_symbol(self, name: str) -> bool:
        return name in self._globals

    def get_package(self, name: str) -> CachedPackageEntry:
        if name not in self._packages:
            raise SymbolLibraryError(f"Package symbol not found in library: {name}")
        return self._packages[name]

    def get_symbol_def(self, name: str) -> SymbolDef:
        return self.get_package(name).symbol_def

    def get_package_element(self, name: str, *, source_lib_override: Optional[str] = None) -> ET.Element:
        entry = self.get_package(name)
        el = copy.deepcopy(entry.element)
        if source_lib_override is not None:
            defn = el.find("Defn")
            if defn is not None:
                defn.attrib["sourceLibName"] = source_lib_override
        return el

    def get_global_symbol(self, name: str) -> CachedGlobalEntry:
        if name not in self._globals:
            raise SymbolLibraryError(f"GlobalSymbol not found in library: {name}")
        return self._globals[name]

    def get_global_symbol_element(self, name: str, *, source_lib_override: Optional[str] = None) -> ET.Element:
        entry = self.get_global_symbol(name)
        el = copy.deepcopy(entry.element)
        if source_lib_override is not None:
            defn = el.find("Defn")
            if defn is not None:
                defn.attrib["sourceLibName"] = source_lib_override
        return el

    def get_global_hotspot(self, name: str) -> tuple[int, int]:
        entry = self.get_global_symbol(name)
        return (entry.hotpt_x, entry.hotpt_y)

    def clone_default_values(self) -> Optional[ET.Element]:
        if self._default_values is None:
            return None
        return copy.deepcopy(self._default_values)

    def find_packages(
        self,
        *,
        prefix: Optional[str] = None,
        footprint: Optional[str] = None,
        pin_count: Optional[int] = None,
        name_contains: Optional[str] = None,
        limit: int = 50,
    ) -> list[CachedPackageEntry]:
        """Filter reusable packages by refdes prefix, footprint, pin count, or substring."""
        p_norm = (prefix or "").strip().upper()
        fp_norm = (footprint or "").strip().upper()
        sub_norm = (name_contains or "").strip().upper()
        matches: list[CachedPackageEntry] = []
        for name in sorted(self._packages.keys()):
            entry = self._packages[name]
            if p_norm and entry.refdes_prefix.upper() != p_norm:
                continue
            if fp_norm and entry.pcb_footprint.upper() != fp_norm:
                continue
            if pin_count is not None and len(entry.symbol_def.pins) != int(pin_count):
                continue
            if sub_norm and sub_norm not in entry.name.upper():
                continue
            matches.append(entry)
            if len(matches) >= max(1, int(limit)):
                break
        return matches

    def compact_catalog(self, *, max_packages: int = 200) -> dict[str, Any]:
        """Return a token-friendly summary suitable for LLM tool context."""
        pkg_list = []
        for name in sorted(self._packages.keys())[: max(0, int(max_packages))]:
            e = self._packages[name]
            pkg_list.append(
                {
                    "name": e.name,
                    "prefix": e.refdes_prefix,
                    "footprint": e.pcb_footprint,
                    "width": e.symbol_def.bbox[2] - e.symbol_def.bbox[0],
                    "height": e.symbol_def.bbox[3] - e.symbol_def.bbox[1],
                    "pins": [
                        {
                            "number": p.number,
                            "name": p.name,
                            "hotpt": [p.hotpt_x, p.hotpt_y],
                        }
                        for p in e.symbol_def.pins
                    ],
                }
            )
        return {
            "total_packages": len(self._packages),
            "truncated": len(self._packages) > len(pkg_list),
            "global_symbols": {
                k: {"hotpt": [v.hotpt_x, v.hotpt_y], "source_lib": v.source_lib}
                for k, v in sorted(self._globals.items())
            },
            "packages": pkg_list,
        }

    def write_compact_catalog(self, path: Path | str, *, max_packages: int = 200) -> None:
        Path(path).write_text(
            json.dumps(self.compact_catalog(max_packages=max_packages), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )


DEFAULT_OLB_XSD_PATH = "D:/Cadence/SPB_17.2/tools/capture/tclscripts/capDB/olb.xsd"


def build_library_xml(
    library: CacheSymbolLibrary,
    *,
    olb_name: str,
    package_names: Optional[list[str] | tuple[str, ...]] = None,
    global_symbol_names: Optional[list[str] | tuple[str, ...]] = None,
    xsd_path: str = DEFAULT_OLB_XSD_PATH,
    source_lib_override: Optional[str] = None,
) -> ET.ElementTree:
    """Build an ``olb.xsd``-aligned ``<Lib>`` XML ready for ``XMATIC_XML2OLB``."""
    root = ET.Element(
        "Lib",
        {
            "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
            "xsi:noNamespaceSchemaLocation": xsd_path,
        },
    )
    ET.SubElement(root, "Defn", name=olb_name)
    defaults = library.clone_default_values()
    if defaults is not None:
        root.append(defaults)

    sel_globals = list(global_symbol_names) if global_symbol_names is not None else []
    for gname in sel_globals:
        gel = library.get_global_symbol_element(gname, source_lib_override=source_lib_override)
        defn = gel.find("Defn")
        if defn is not None and source_lib_override is None:
            defn.attrib.pop("sourceLibName", None)
        root.append(gel)

    sel_pkgs = list(package_names) if package_names is not None else list(library.package_names)
    for pname in sel_pkgs:
        pel = library.get_package_element(pname, source_lib_override=source_lib_override)
        defn = pel.find("Defn")
        if defn is not None and source_lib_override is None:
            defn.attrib.pop("sourceLibName", None)
        root.append(pel)

    ET.indent(root, space="  ")
    return ET.ElementTree(root)


def write_library_xml(tree: ET.ElementTree, path: Path | str) -> None:
    """Write ``<Lib>`` XML with Capture 17.2's exact UTF-8 standalone=\"no\" header."""
    body = ET.tostring(tree.getroot(), encoding="unicode")
    Path(path).write_text(
        '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n' + body + "\n",
        encoding="utf-8",
    )


def _int_attr(el: Optional[ET.Element], key: str, default: int = 0) -> int:
    if el is None:
        return default
    raw = el.attrib.get(key)
    if raw is None or raw == "":
        return default
    return int(raw)


def _parse_package(pkg: ET.Element) -> Optional[CachedPackageEntry]:
    defn = pkg.find("Defn")
    if defn is None:
        return None
    name = defn.attrib.get("name", "").strip()
    if not name:
        return None
    nv = pkg.find("LibPart/NormalView")
    if nv is None:
        return None
    bb = nv.find("SymbolBBox/Defn")
    x1 = _int_attr(bb, "x1", 0)
    y1 = _int_attr(bb, "y1", 0)
    x2 = _int_attr(bb, "x2", 20)
    y2 = _int_attr(bb, "y2", 20)
    if x2 <= x1:
        x2 = x1 + 10
    if y2 <= y1:
        y2 = y1 + 10

    # Map pin position index -> physical pin number from <PhysicalPart>/<PinNumber>
    pin_num_by_pos: dict[int, str] = {}
    for pn in pkg.findall("LibPart/PhysicalPart/PinNumber/Defn"):
        pos = _int_attr(pn, "position", -1)
        num = pn.attrib.get("number", "").strip()
        if pos >= 0 and num:
            pin_num_by_pos[pos] = num

    raw_pins: list[tuple[int, PinDef]] = []
    for idx, sp in enumerate(nv.findall("SymbolPinScalar/Defn")):
        pos = _int_attr(sp, "position", idx)
        pin_name = sp.attrib.get("name", "").strip() or str(pos + 1)
        pin_num = pin_num_by_pos.get(pos, pin_name)
        raw_pins.append(
            (
                pos,
                PinDef(
                    number=pin_num,
                    name=pin_name,
                    start_x=_int_attr(sp, "startX", 0),
                    start_y=_int_attr(sp, "startY", 0),
                    hotpt_x=_int_attr(sp, "hotptX", 0),
                    hotpt_y=_int_attr(sp, "hotptY", 0),
                    pin_type=_int_attr(sp, "type", 4),
                ),
            )
        )
    # Sort pins strictly by <position> so PortInstScalar / PortOccurrence indices match
    raw_pins.sort(key=lambda item: item[0])
    pins = tuple(p for _, p in raw_pins)
    if not pins:
        return None

    prefix = defn.attrib.get("refdesPrefix", "").strip()
    footprint = defn.attrib.get("pcbFootprint", "").strip()
    source_lib = defn.attrib.get("sourceLibName", "").strip()

    sym_def = SymbolDef(
        name=name,
        refdes_prefix=prefix,
        default_footprint=footprint,
        bbox=(x1, y1, x2, y2),
        pins=pins,
    )
    return CachedPackageEntry(
        name=name,
        refdes_prefix=prefix,
        pcb_footprint=footprint,
        source_lib=source_lib,
        symbol_def=sym_def,
        element=copy.deepcopy(pkg),
    )


def _parse_global_symbol(gs: ET.Element) -> Optional[CachedGlobalEntry]:
    defn = gs.find("Defn")
    if defn is None:
        return None
    name = defn.attrib.get("name", "").strip()
    if not name:
        return None
    pin = gs.find("SymbolPinScalar/Defn")
    return CachedGlobalEntry(
        name=name,
        source_lib=defn.attrib.get("sourceLibName", "").strip(),
        hotpt_x=_int_attr(pin, "hotptX", 0),
        hotpt_y=_int_attr(pin, "hotptY", 0),
        element=copy.deepcopy(gs),
    )
