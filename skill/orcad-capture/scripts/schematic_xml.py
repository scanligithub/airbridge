# -*- coding: utf-8 -*-
"""Capture 17.2 XMATIC XML catalog extractor and declarative DSN XML builder.

Generates ``dsn.xsd``-aligned XML verified against live Capture 17.2
``XMATIC_DSN2XML`` / ``XMATIC_XML2DSN`` output.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from schematic_ir import PageIR, PartSpec, SymbolDef, WireSpec, validate_page_ir


DEFAULT_XSD_PATH = "D:/Cadence/SPB_17.2/tools/capture/tclscripts/capDB/dsn.xsd"
DEFAULT_CAPSYM_LIB = r"C:\Cadence\SPB_17.2\tools\capture\library\CAPSYM.OLB"
DEFAULT_DESIGN_LIB = r"E:\_airbridge_temp\ai_generated.olb"

_GLOBAL_HOTSPOTS: dict[str, tuple[int, int]] = {
    "VCC_BAR": (10, 10),
    "GND_POWER": (10, 0),
}


def extract_catalog(xml_path: Path | str) -> dict[str, Any]:
    """Extract compact reusable symbol/package/page catalog via streaming parser."""
    from xml_stream import extract_catalog_streaming

    cat = extract_catalog_streaming(xml_path)
    return {
        "global_symbols": cat["global_symbols"],
        "packages": {
            name: {
                "refdes_prefix": info["refdes_prefix"],
                "pcb_footprint": info["pcb_footprint"],
                "bbox": info["bbox"],
                "pins": info["pins"],
            }
            for name, info in cat["packages"].items()
        },
        "pages": cat["pages"],
    }


class _IdGen:
    def __init__(self, start: int = 100):
        self._next = start

    def take(self) -> str:
        val = str(self._next)
        self._next += 1
        return val


def _el(parent: ET.Element, tag: str, **attrs: str) -> ET.Element:
    return ET.SubElement(parent, tag, attrs)


def _add_prop_font(parent: ET.Element, font_name: str = "Arial", height: int = -9) -> None:
    pf = _el(parent, "PropFont")
    _el(
        pf,
        "Defn",
        charset="0",
        escapement="0",
        height=str(height),
        italic="0",
        name=font_name,
        orientation="0",
        weight="400",
        width="4",
    )


def _add_display_prop(
    parent: ET.Element,
    tag: str,
    *,
    name: str,
    loc_x: int,
    loc_y: int,
    disp_val: int = 1,
    db_id: Optional[str] = None,
    font_name: str = "Arial",
    color: int = 48,
) -> None:
    dp = _el(parent, tag)
    attrs = {
        "locX": str(loc_x),
        "locY": str(loc_y),
        "name": name,
        "rotation": "0",
        "textJustification": "0",
    }
    if db_id is not None:
        attrs["dbId"] = db_id
    _el(dp, "Defn", **attrs)
    _add_prop_font(dp, font_name=font_name)
    _el(_el(dp, "PropColor"), "Defn", val=str(color))
    _el(_el(dp, "PropDispType"), "Defn", ValueIfValueExist="0", val=str(disp_val))


def _add_pin_flags(pin_el: ET.Element, *, is_long: int = 1) -> None:
    for tag, val in (
        ("IsLong", is_long),
        ("IsClock", 0),
        ("IsDot", 0),
        ("IsLeftPointing", 0),
        ("IsRightPointing", 0),
        ("IsNetStyle", 0),
        ("IsNoConnect", 0),
        ("IsGlobal", 0),
        ("IsNumberVisible", 1),
    ):
        _el(_el(pin_el, tag), "Defn", val=str(val))


def _add_line(parent: ET.Element, x1: int, y1: int, x2: int, y2: int, line_width: int = 0) -> None:
    _el(
        _el(parent, "Line"),
        "Defn",
        lineStyle="0",
        lineWidth=str(line_width),
        x1=str(x1),
        x2=str(x2),
        y1=str(y1),
        y2=str(y2),
    )


def _add_rect(parent: ET.Element, x1: int, y1: int, x2: int, y2: int, line_width: int = 0) -> None:
    _el(
        _el(parent, "Rect"),
        "Defn",
        fillStyle="1",
        hatchStyle="0",
        lineStyle="0",
        lineWidth=str(line_width),
        x1=str(x1),
        x2=str(x2),
        y1=str(y1),
        y2=str(y2),
    )


def _build_global_symbol(cache: ET.Element, name: str, capsym_lib: str) -> None:
    gs = _el(cache, "GlobalSymbol")
    _el(gs, "Defn", name=name, sourceLibName=capsym_lib)
    if name == "VCC_BAR":
        _add_display_prop(gs, "SymbolDisplayProp", name="Name", loc_x=0, loc_y=-10, disp_val=1, font_name="")
        _el(_el(gs, "SymbolBBox"), "Defn", x1="0", x2="20", y1="0", y2="10")
        _add_line(gs, 10, 0, 10, 10)
        _add_line(gs, 4, 0, 16, 0, line_width=1)
        pin = _el(gs, "SymbolPinScalar")
        _el(pin, "Defn", hotptX="10", hotptY="10", name="$PIN0", position="0", startX="10", startY="10", type="7", visible="0")
        _add_pin_flags(pin, is_long=0)
    elif name == "GND_POWER":
        _el(_el(gs, "SymbolBBox"), "Defn", x1="0", x2="20", y1="0", y2="10")
        _add_line(gs, 0, 0, 20, 0)
        _add_line(gs, 3, 3, 17, 3)
        _add_line(gs, 6, 6, 14, 6)
        _add_line(gs, 9, 9, 11, 9)
        pin = _el(gs, "SymbolPinScalar")
        _el(pin, "Defn", hotptX="10", hotptY="0", name="GND", position="0", startX="10", startY="0", type="7", visible="0")
        _add_pin_flags(pin, is_long=0)
    else:
        raise ValueError(f"Unsupported built-in GlobalSymbol: {name}")


def _build_package(cache: ET.Element, sym: SymbolDef, source_lib: str) -> None:
    pkg = _el(cache, "Package")
    _el(
        pkg,
        "Defn",
        alphabeticNumbering="2",
        isHomogeneous="1",
        name=sym.name,
        pcbFootprint=sym.default_footprint,
        pcbLib="",
        refdesPrefix=sym.refdes_prefix,
        sourceLibName=source_lib,
    )
    lp = _el(pkg, "LibPart")
    _el(lp, "Defn", CellName=sym.name)
    nv = _el(lp, "NormalView")
    _el(nv, "Defn", suffix=".Normal")
    _add_display_prop(nv, "SymbolDisplayProp", name="Part Reference", loc_x=0, loc_y=-10, disp_val=1)
    _add_display_prop(nv, "SymbolDisplayProp", name="Value", loc_x=0, loc_y=sym.bbox[3] + 10, disp_val=1)
    _el(_el(nv, "SymbolColor"), "Defn", val="48")
    x1, y1, x2, y2 = sym.bbox
    _el(_el(nv, "SymbolBBox"), "Defn", x1=str(x1), x2=str(x2), y1=str(y1), y2=str(y2))
    _el(_el(nv, "IsPinNumbersVisible"), "Defn", val="1" if sym.pin_numbers_visible else "0")
    _el(_el(nv, "IsPinNamesRotated"), "Defn", val="1")
    _el(_el(nv, "IsPinNamesVisible"), "Defn", val="1" if sym.pin_names_visible else "0")
    _el(_el(nv, "ContentsLibName"), "Defn", name="")
    _el(_el(nv, "ContentsViewName"), "Defn", name="")
    _el(_el(nv, "ContentsViewType"), "Defn", type="0")
    _el(_el(nv, "PartValue"), "Defn", name=sym.name)
    _el(_el(nv, "Reference"), "Defn", name="")

    if sym.kind == "box":
        _add_rect(nv, x1, y1, x2, y2, line_width=0)
    elif sym.kind == "resistor":
        # Clean vertical resistor body inside (0,0)-(20,30), pins at (10,0) and (10,30)
        _add_line(nv, 10, 0, 10, 5)
        _add_rect(nv, 5, 5, 15, 25, line_width=0)
        _add_line(nv, 10, 25, 10, 30)
    elif sym.kind == "capacitor":
        # Clean vertical parallel-plate capacitor inside (0,0)-(20,10)
        _add_line(nv, 10, 0, 10, 3)
        _add_line(nv, 2, 3, 18, 3, line_width=1)
        _add_line(nv, 2, 7, 18, 7, line_width=1)
        _add_line(nv, 10, 7, 10, 10)
    else:
        _add_rect(nv, x1, y1, x2, y2, line_width=0)

    for idx, pin in enumerate(sym.pins):
        sp = _el(nv, "SymbolPinScalar")
        _el(
            sp,
            "Defn",
            hotptX=str(pin.hotpt_x),
            hotptY=str(pin.hotpt_y),
            name=pin.name,
            position=str(idx),
            startX=str(pin.start_x),
            startY=str(pin.start_y),
            type=str(pin.pin_type),
            visible="1",
        )
        _add_pin_flags(sp, is_long=1)

    # Physical Part definition belongs inside <LibPart> with bare <Defn />
    phys = _el(lp, "PhysicalPart")
    _el(phys, "Defn")
    for idx, pin in enumerate(sym.pins):
        _el(
            _el(phys, "PinNumber"),
            "Defn",
            number=pin.number,
            position=str(idx),
        )


_OFFPAGE_HOTSPOTS: dict[str, tuple[int, int]] = {
    "OFFPAGELEFT-L": (0, 5),
    "OFFPAGELEFT-R": (20, 5),
}


def _build_offpage_symbol(cache: ET.Element, sym_name: str, capsym_lib: str) -> None:
    """Emit a minimal dsn.xsd-aligned <OffPageSymbol> inside <Cache>."""
    op = _el(cache, "OffPageSymbol")
    _el(op, "Defn", name=sym_name, sourceLibName=capsym_lib)
    _el(_el(op, "SymbolBBox"), "Defn", x1="0", x2="20", y1="0", y2="10")
    nv = _el(op, "NormalView")
    _el(nv, "Defn", suffix="")
    _add_line(nv, 0, 5, 6, 0)
    _add_line(nv, 6, 0, 20, 0)
    _add_line(nv, 20, 0, 20, 10)
    _add_line(nv, 20, 10, 6, 10)
    _add_line(nv, 6, 10, 0, 5)
    pin = _el(nv, "SymbolPinScalar")
    _el(
        pin,
        "Defn",
        hotptX="0" if sym_name.endswith("-L") else "20",
        hotptY="5",
        name=sym_name,
        position="0",
        startX="0" if sym_name.endswith("-L") else "20",
        startY="5",
        type="4",
        visible="0",
    )
    _add_pin_flags(pin, is_long=0)


def _add_graphic_box(
    parent: ET.Element,
    ids: _IdGen,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    line_style: int = 0,
    line_width: int = 0,
    color: int = 48,
) -> None:
    gb = _el(parent, "GraphicBoxInst")
    _el(
        gb,
        "Defn",
        color=str(color),
        dbId=ids.take(),
        fillStyle="1",
        hatchStyle="0",
        lineStyle=str(line_style),
        lineWidth=str(line_width),
        locX=str(min(x1, x2)),
        locY=str(min(y1, y2)),
        name="",
        rotation="0",
        x1=str(min(x1, x2)),
        x2=str(max(x1, x2)),
        y1=str(min(y1, y2)),
        y2=str(max(y1, y2)),
    )


def _add_comment_text(
    parent: ET.Element,
    ids: _IdGen,
    text: str,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    height: int = -10,
) -> None:
    gt = _el(parent, "GraphicCommentTextInst")
    _el(
        gt,
        "Defn",
        color="48",
        dbId=ids.take(),
        locX=str(x1),
        locY=str(y1),
        name=text,
        rotation="0",
        textJustification="0",
        x1=str(x1),
        x2=str(x2),
        y1=str(y1),
        y2=str(y2),
    )
    _el(
        _el(gt, "TextFont"),
        "Defn",
        charset="0",
        escapement="0",
        height=str(height),
        italic="0",
        name="Arial",
        orientation="0",
        weight="400",
        width="4",
    )


def _add_page_defaults(pg: ET.Element, page: PageIR) -> None:
    _el(_el(pg, "TitleblockDisplayed"), "Defn", val="0")
    _el(_el(pg, "BorderDisplayed"), "Defn", val="1")
    _el(_el(pg, "GridRefDisplayed"), "Defn", val="1")
    _el(_el(pg, "PageSizeInfo"), "Defn", IsMetric="0", PinToPin="100", height=str(page.height), width=str(page.width))
    _el(_el(pg, "PageSize"), "Defn", val=page.size_name)
    _el(_el(pg, "OuterBorderMagin"), "Defn", x="0", y="0")
    _el(_el(pg, "OuterLineStyle"), "Defn", val="0")
    _el(_el(pg, "OuterLineWidth"), "Defn", val="0")
    _el(_el(pg, "OuterBorderIsVisible"), "Defn", val="1")
    _el(_el(pg, "InnerBorderMargin"), "Defn", x="0", y="0")
    _el(_el(pg, "InnerLineStyle"), "Defn", val="0")
    _el(_el(pg, "InnerLineWidth"), "Defn", val="0")
    _el(_el(pg, "InnerLineVisible"), "Defn", val="1")
    _el(_el(pg, "Color"), "Defn", val="48")
    _el(
        _el(pg, "Font"),
        "Defn",
        charset="0",
        escapement="0",
        height="-12",
        italic="0",
        name="Arial",
        orientation="0",
        weight="400",
        width="5",
    )
    _el(_el(pg, "LabelColor"), "Defn", val="48")
    _el(_el(pg, "HorizontalCount"), "Defn", count="5")
    _el(_el(pg, "HorizontalWidth"), "Defn", val="20")
    _el(_el(pg, "HorizontalChar"), "Defn", val="0")
    _el(_el(pg, "HorizontalVisible"), "Defn", val="1")
    _el(_el(pg, "HorizontalAscending"), "Defn", val="1")
    _el(_el(pg, "HorizontalStyle"), "Defn", val="0")
    _el(_el(pg, "HorizontalSeparatorWidth"), "Defn", val="0")
    _el(_el(pg, "VerticalCount"), "Defn", count="4")
    _el(_el(pg, "VerticalWidth"), "Defn", val="20")
    _el(_el(pg, "VerticalChar"), "Defn", val="1")
    _el(_el(pg, "VerticalVisible"), "Defn", val="1")
    _el(_el(pg, "VerticalAscending"), "Defn", val="1")
    _el(_el(pg, "VerticalStyle"), "Defn", val="0")
    _el(_el(pg, "VerticalSeparatorWidth"), "Defn", val="0")
    now_utc = datetime.now(timezone.utc)
    date_str = now_utc.strftime("%A, %B %d, %Y")
    time_str = now_utc.strftime("%H:%M:%S")
    _el(
        _el(pg, "PageDateTime"),
        "Defn",
        createDate=date_str,
        createTime=time_str,
        modifyDate=date_str,
        modifyTime=time_str,
    )


def _junction_points(wires: Sequence[WireSpec]) -> set[tuple[int, int]]:
    degree: Counter[tuple[int, int]] = Counter()
    for w in wires:
        degree[(w.x1, w.y1)] += 1
        degree[(w.x2, w.y2)] += 1
    return {pt for pt, cnt in degree.items() if cnt >= 3}


def _populate_page(
    pg: ET.Element,
    page: PageIR,
    *,
    ids: _IdGen,
    occ_design: ET.Element,
    global_lib_by_name: Mapping[str, str],
    global_hotspot_by_name: Mapping[str, tuple[int, int]],
    pkg_lib_by_name: Mapping[str, str],
    capsym_lib: str,
    source_lib: str,
) -> None:
    """Populate one ``<Page>`` element and append its ``<InstOccurrence>`` entries."""
    _el(pg, "Defn", name=page.name)
    _add_page_defaults(pg, page)

    junctions = _junction_points(page.wires)
    wires_by_net: dict[str, list[WireSpec]] = {}
    for w in page.wires:
        wires_by_net.setdefault(w.net, []).append(w)

    placed_aliases: set[tuple[int, int]] = set()
    for net_name in sorted(wires_by_net.keys()):
        ns = _el(pg, "NetScalar")
        _el(ns, "Defn", name="")
        for w in wires_by_net[net_name]:
            ws = _el(ns, "WireScalar")
            _el(
                ws,
                "Defn",
                dbId=ids.take(),
                endX=str(w.x2),
                endY=str(w.y2),
                name="",
                startX=str(w.x1),
                startY=str(w.y1),
            )
            _el(_el(ws, "WireColor"), "Defn", val="48")
            _el(_el(ws, "WireLineStyle"), "Defn", val="0")
            _el(_el(ws, "WireLineWidth"), "Defn", val="0")
            _el(
                _el(ws, "WireBBox"),
                "Defn",
                x1=str(min(w.x1, w.x2)),
                x2=str(max(w.x1, w.x2)),
                y1=str(min(w.y1, w.y2)),
                y2=str(max(w.y1, w.y2)),
            )
            for a in page.aliases:
                if (a.x, a.y) in placed_aliases:
                    continue
                if a.name != net_name:
                    continue
                on_x = min(w.x1, w.x2) <= a.x <= max(w.x1, w.x2)
                on_y = min(w.y1, w.y2) <= a.y <= max(w.y1, w.y2)
                if on_x and on_y:
                    al = _el(ws, "Alias")
                    _el(
                        al,
                        "Defn",
                        color="48",
                        dbId=ids.take(),
                        locX=str(a.x),
                        locY=str(a.y),
                        name=a.name,
                        rotation=str(a.rotation),
                    )
                    _el(_el(al, "AliasBBox"), "Defn", x1="0", x2="0", y1="0", y2="0")
                    _el(
                        _el(al, "AliasFont"),
                        "Defn",
                        charset="0",
                        escapement="0",
                        height="-9",
                        italic="0",
                        name="Courier New",
                        orientation="0",
                        weight="400",
                        width="0",
                    )
                    placed_aliases.add((a.x, a.y))
            for pt in ((w.x1, w.y1), (w.x2, w.y2)):
                if pt in junctions:
                    _el(_el(ws, "Junction"), "Defn", locX=str(pt[0]), locY=str(pt[1]))

    for g in page.globals:
        hx, hy = global_hotspot_by_name.get(g.symbol_name, _GLOBAL_HOTSPOTS.get(g.symbol_name, (0, 0)))
        gl = _el(pg, "Global")
        _el(
            gl,
            "Defn",
            color="48",
            dbId=ids.take(),
            libName=global_lib_by_name.get(g.symbol_name, capsym_lib),
            locX=str(g.x - hx),
            locY=str(g.y - hy),
            mirror="0",
            name=g.name,
            rotation="0",
            symbolName=g.symbol_name,
        )
        if g.symbol_name == "VCC_BAR":
            _add_display_prop(
                gl,
                "GlobalDisplayProp",
                name="Name",
                loc_x=0,
                loc_y=-12,
                disp_val=1,
                db_id=ids.take(),
            )

    for part in page.parts:
        sym = page.symbols[part.symbol]
        inst_id = ids.take()
        pi = _el(pg, "PartInst")
        _el(
            pi,
            "Defn",
            color="48",
            dbId=inst_id,
            deviceDesignator="",
            libName=pkg_lib_by_name.get(sym.name, source_lib),
            locX=str(part.x),
            locY=str(part.y),
            mirror="0",
            name=f"INS{inst_id}",
            pkgName=sym.name,
            rotation=str(part.rotation),
        )
        _el(_el(pi, "GraphicName"), "Defn", name=f"{sym.name}.Normal")
        _add_display_prop(
            pi,
            "PartInstDisplayProp",
            name="Part Reference",
            loc_x=part.ref_offset[0],
            loc_y=part.ref_offset[1],
            disp_val=1,
            db_id=ids.take(),
        )
        _add_display_prop(
            pi,
            "PartInstDisplayProp",
            name="Value",
            loc_x=part.val_offset[0],
            loc_y=part.val_offset[1],
            disp_val=1,
            db_id=ids.take(),
        )
        _el(_el(pi, "PartInstUserProp"), "Defn", name="PCB Footprint", val=part.footprint)
        _el(_el(pi, "ContentsLibName"), "Defn", name="")
        _el(_el(pi, "ContentsViewName"), "Defn", name="")
        _el(_el(pi, "ContentsViewType"), "Defn", type="0")
        _el(_el(pi, "IsPrimitiveProp"), "Defn", type="2")
        _el(_el(pi, "PartValue"), "Defn", name=part.value)
        _el(_el(pi, "Reference"), "Defn", name=part.ref)

        inst_occ = _el(occ_design, "InstOccurrence")
        _el(inst_occ, "Defn", refInstId=inst_id)
        _el(_el(inst_occ, "OccUserProp"), "Defn", name="ID", val=ids.take())

        for idx, pin in enumerate(sym.pins):
            is_nc = part.pins.get(pin.number, "").upper() == "NC"
            pis = _el(pi, "PortInstScalar")
            _el(
                pis,
                "Defn",
                IsPlacedInstPin="1",
                dbId=ids.take(),
                hotptX=str(pin.hotpt_x),
                hotptY=str(pin.hotpt_y),
                name=pin.name,
                position=str(idx),
                startX=str(pin.start_x),
                startY=str(pin.start_y),
                type=str(pin.pin_type),
                visible="1",
            )
            _el(_el(pis, "IsNoConnect"), "Defn", val="1" if is_nc else "0")

            pocc = _el(inst_occ, "PortOccurrence")
            _el(
                pocc,
                "Defn",
                keyType="PinPosition",
                refBusMemberName="",
                refKey=str(idx),
                refPortName=pin.name,
            )
            _el(_el(pocc, "OccUserProp"), "Defn", name="ID", val=ids.take())
            _el(_el(pocc, "OccUserProp"), "Defn", name="Path Name", val=f"{part.ref}/{pin.name}")

    for cm in page.comments:
        _add_comment_text(pg, ids, cm.text, cm.x1, cm.y1, cm.x2, cm.y2)

    buses_by_name: dict[str, list[Any]] = {}
    for b in page.buses:
        buses_by_name.setdefault(b.name, []).append(b)
    for bus_name in sorted(buses_by_name.keys()):
        nb = _el(pg, "NetBus")
        _el(nb, "Defn", name=bus_name)
        for b in buses_by_name[bus_name]:
            wb = _el(nb, "WireBus")
            _el(
                wb,
                "Defn",
                dbId=ids.take(),
                endX=str(b.x2),
                endY=str(b.y2),
                name=bus_name,
                startX=str(b.x1),
                startY=str(b.y1),
            )
            _el(_el(wb, "WireColor"), "Defn", val="48")
            _el(_el(wb, "WireLineStyle"), "Defn", val="0")
            _el(_el(wb, "WireLineWidth"), "Defn", val="2")
            _el(
                _el(wb, "WireBBox"),
                "Defn",
                x1=str(min(b.x1, b.x2)),
                x2=str(max(b.x1, b.x2)),
                y1=str(min(b.y1, b.y2)),
                y2=str(max(b.y1, b.y2)),
            )

    for be in page.bus_entries:
        eb = _el(pg, "BusEntry")
        _el(eb, "Defn", busX=str(be.bus_x), busY=str(be.bus_y), endX=str(be.end_x), endY=str(be.end_y))

    for op in page.offpages:
        hx, hy = _OFFPAGE_HOTSPOTS.get(op.symbol_name, (0, 5))
        opc = _el(pg, "OffPageConnector")
        _el(
            opc,
            "Defn",
            color="48",
            dbId=ids.take(),
            libName=capsym_lib,
            locX=str(op.x - hx),
            locY=str(op.y - hy),
            mirror="0",
            name=op.name,
            rotation=str(op.rotation),
            symbolName=op.symbol_name,
        )

    for box in page.boxes:
        _add_graphic_box(pg, ids, box.x1, box.y1, box.x2, box.y2, line_style=box.line_style)
        if box.label:
            _add_comment_text(
                pg, ids, box.label, box.x1 + 20, box.y1 + 10, box.x2 - 20, box.y1 + 40, height=-12
            )

    tb = page.title_block
    if tb is not None:
        tw, th = 1400, 320
        bx2 = max(tw + 100, int(page.width) - 100)
        by2 = max(th + 100, int(page.height) - 100)
        bx1, by1 = bx2 - tw, by2 - th
        _add_graphic_box(pg, ids, bx1, by1, bx2, by2, line_style=0, line_width=1)
        rows = [
            f"TITLE: {tb.title or page.name}",
            f"DOC: {tb.doc_number}    REV: {tb.rev}",
            f"SHEET: {tb.page_num}/{tb.total_pages}    DATE: {tb.date}",
        ]
        for idx, line in enumerate(rows):
            ry1 = by1 + 24 + idx * 92
            _add_comment_text(pg, ids, line, bx1 + 24, ry1, bx2 - 24, ry1 + 70, height=-14)


def build_multi_page_design_xml(
    pages: Sequence[PageIR],
    *,
    design_dsn_name: str,
    schematic_name: str = "Schematic",
    template_xml_path: Optional[Path | str] = None,
    symbol_library: Optional[Any] = None,
    xsd_path: str = DEFAULT_XSD_PATH,
    capsym_lib: str = DEFAULT_CAPSYM_LIB,
    source_lib: str = DEFAULT_DESIGN_LIB,
) -> ET.ElementTree:
    """Build a multi-page Capture 17.2 ``<Design>`` XML with shared deduplicated ``<Cache>``.

    Validates every page and rejects duplicate page names or duplicate refdes across pages.
    """
    if not pages:
        raise ValueError("build_multi_page_design_xml requires at least one PageIR")
    seen_pages: set[str] = set()
    seen_refs: dict[str, str] = {}
    for page in pages:
        validate_page_ir(page)
        if page.name in seen_pages:
            raise ValueError(f"Duplicate page name in multi-page design: {page.name}")
        seen_pages.add(page.name)
        for part in page.parts:
            if part.ref in seen_refs:
                raise ValueError(
                    f"Duplicate refdes '{part.ref}' across pages '{seen_refs[part.ref]}' and '{page.name}'"
                )
            seen_refs[part.ref] = page.name

    ids = _IdGen(1000)
    root = ET.Element(
        "Design",
        {
            "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
            "xsi:noNamespaceSchemaLocation": xsd_path,
        },
    )
    _el(
        root,
        "Defn",
        name=design_dsn_name,
        objectType="SCHEMATIC",
        rootName=schematic_name,
        useExplicitDbId="1",
    )

    template_defaults: Optional[ET.Element] = None
    if template_xml_path is not None and Path(template_xml_path).is_file():
        tpl_root = ET.parse(str(template_xml_path)).getroot()
        found = tpl_root.find("DefaultValues")
        if found is not None:
            template_defaults = copy.deepcopy(found)
    elif symbol_library is not None and hasattr(symbol_library, "clone_default_values"):
        template_defaults = symbol_library.clone_default_values()
    if template_defaults is not None:
        root.append(template_defaults)

    cache = _el(root, "Cache")
    _el(cache, "Defn")
    needed_globals = sorted({g.symbol_name for pg in pages for g in pg.globals})
    global_lib_by_name: dict[str, str] = {}
    global_hotspot_by_name: dict[str, tuple[int, int]] = {}
    for gname in needed_globals:
        if symbol_library is not None and symbol_library.has_global_symbol(gname):
            g_entry = symbol_library.get_global_symbol(gname)
            cache.append(symbol_library.get_global_symbol_element(gname))
            global_lib_by_name[gname] = g_entry.source_lib or capsym_lib
            global_hotspot_by_name[gname] = (g_entry.hotpt_x, g_entry.hotpt_y)
        else:
            _build_global_symbol(cache, gname, capsym_lib)
            global_lib_by_name[gname] = capsym_lib
            global_hotspot_by_name[gname] = _GLOBAL_HOTSPOTS.get(gname, (0, 0))

    needed_offpages = sorted({op.symbol_name for pg in pages for op in pg.offpages})
    for op_sym in needed_offpages:
        _build_offpage_symbol(cache, op_sym, capsym_lib)

    pkg_symbols: dict[str, Any] = {}
    for pg in pages:
        for part in pg.parts:
            pkg_symbols.setdefault(part.symbol, pg.symbols[part.symbol])
    pkg_lib_by_name: dict[str, str] = {}
    for sym_name in sorted(pkg_symbols.keys()):
        if symbol_library is not None and symbol_library.has_package(sym_name):
            p_entry = symbol_library.get_package(sym_name)
            cache.append(symbol_library.get_package_element(sym_name))
            pkg_lib_by_name[sym_name] = p_entry.source_lib or source_lib
        else:
            _build_package(cache, pkg_symbols[sym_name], source_lib)
            pkg_lib_by_name[sym_name] = source_lib

    sch = _el(root, "Schematic")
    _el(sch, "Defn", name=schematic_name)

    occ_root = _el(root, "Occurrences")
    _el(occ_root, "Defn")
    occ_design = _el(occ_root, "InstOccurrence")
    _el(occ_design, "Defn", refInstId="-1")

    for page in pages:
        pg_el = _el(sch, "Page")
        _populate_page(
            pg_el,
            page,
            ids=ids,
            occ_design=occ_design,
            global_lib_by_name=global_lib_by_name,
            global_hotspot_by_name=global_hotspot_by_name,
            pkg_lib_by_name=pkg_lib_by_name,
            capsym_lib=capsym_lib,
            source_lib=source_lib,
        )

    max_db_id_el = ET.Element("MaxDbId")
    ET.SubElement(max_db_id_el, "Defn", val=str(ids._next))
    sch.insert(1, max_db_id_el)

    ET.indent(root, space="  ")
    return ET.ElementTree(root)


def build_design_xml(
    page: PageIR,
    *,
    design_dsn_name: str,
    template_xml_path: Optional[Path | str] = None,
    symbol_library: Optional[Any] = None,
    xsd_path: str = DEFAULT_XSD_PATH,
    capsym_lib: str = DEFAULT_CAPSYM_LIB,
    source_lib: str = DEFAULT_DESIGN_LIB,
) -> ET.ElementTree:
    """Build a complete Capture 17.2 ``<Design>`` XML from a single validated ``PageIR``."""
    return build_multi_page_design_xml(
        [page],
        design_dsn_name=design_dsn_name,
        schematic_name=page.schematic,
        template_xml_path=template_xml_path,
        symbol_library=symbol_library,
        xsd_path=xsd_path,
        capsym_lib=capsym_lib,
        source_lib=source_lib,
    )


def write_design_xml(tree: ET.ElementTree, path: Path | str) -> None:
    """Write XML with Capture 17.2's exact UTF-8 standalone="no" header."""
    body = ET.tostring(tree.getroot(), encoding="unicode")
    Path(path).write_text(
        '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n' + body + "\n",
        encoding="utf-8",
    )
