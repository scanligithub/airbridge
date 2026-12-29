# -*- coding: utf-8 -*-
"""Declarative schematic IR schema, validation, auto-layout, and Dbo reconciliation.

Keeps LLM-authored schematic specs strictly semantic (parts, refdes, values,
footprints, pins->nets, power/ground rails, NC pins, notes).  Coordinates and
orthogonal wires are computed deterministically on Capture's 10-unit grid.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence


GRID = 10


class SchematicIRError(ValueError):
    """Raised when a schematic IR document fails validation."""


@dataclass(frozen=True)
class PinDef:
    number: str
    name: str
    hotpt_x: int
    hotpt_y: int
    start_x: int
    start_y: int
    pin_type: int = 4  # 4 = passive, 7 = power, 0 = input, 2 = output


@dataclass(frozen=True)
class SymbolDef:
    name: str
    refdes_prefix: str
    default_footprint: str
    bbox: tuple[int, int, int, int]  # x1, y1, x2, y2
    pins: tuple[PinDef, ...]
    kind: str = "box"  # "box" | "resistor" | "capacitor"
    pin_names_visible: bool = True
    pin_numbers_visible: bool = True

    def pin_by_number(self, number: str) -> PinDef:
        key = str(number).strip()
        for pin in self.pins:
            if pin.number == key:
                return pin
        raise SchematicIRError(f"Symbol '{self.name}' has no pin number '{key}'")


@dataclass(frozen=True)
class PartSpec:
    ref: str
    symbol: str
    value: str
    footprint: str
    pins: Mapping[str, str]  # pin_number -> net_name (or "NC")
    x: int
    y: int
    rotation: int = 0
    role: str = ""  # optional placement hint / label
    ref_offset: tuple[int, int] = (0, -10)
    val_offset: tuple[int, int] = (0, 20)


@dataclass(frozen=True)
class WireSpec:
    x1: int
    y1: int
    x2: int
    y2: int
    net: str = ""


@dataclass(frozen=True)
class GlobalSpec:
    name: str
    symbol_name: str  # "VCC_BAR" | "GND_POWER"
    x: int  # connection hotspot X on page
    y: int  # connection hotspot Y on page


@dataclass(frozen=True)
class AliasSpec:
    name: str
    x: int
    y: int
    rotation: int = 0


@dataclass(frozen=True)
class OffPageSpec:
    name: str
    x: int  # connection hotspot X on page
    y: int  # connection hotspot Y on page
    symbol_name: str = "OFFPAGELEFT-L"
    direction: str = "bidirectional"  # "in" | "out" | "bidirectional"
    rotation: int = 0


@dataclass(frozen=True)
class CommentSpec:
    text: str
    x1: int
    y1: int
    x2: int
    y2: int


@dataclass(frozen=True)
class BusSpec:
    name: str
    x1: int
    y1: int
    x2: int
    y2: int


@dataclass(frozen=True)
class BusEntrySpec:
    bus_x: int
    bus_y: int
    end_x: int
    end_y: int


@dataclass(frozen=True)
class BoxSpec:
    x1: int
    y1: int
    x2: int
    y2: int
    label: str = ""
    line_style: int = 1  # 1=dashed functional box, 0=solid


@dataclass(frozen=True)
class TitleBlockSpec:
    title: str = ""
    doc_number: str = ""
    rev: str = ""
    page_num: str = ""
    total_pages: str = ""
    date: str = ""


@dataclass(frozen=True)
class PageIR:
    schematic: str
    name: str
    size_name: str = "B"
    width: int = 15200
    height: int = 9700
    parts: tuple[PartSpec, ...] = ()
    wires: tuple[WireSpec, ...] = ()
    globals: tuple[GlobalSpec, ...] = ()
    aliases: tuple[AliasSpec, ...] = ()
    comments: tuple[CommentSpec, ...] = ()
    symbols: Mapping[str, SymbolDef] = field(default_factory=dict)
    offpages: tuple[OffPageSpec, ...] = ()
    buses: tuple[BusSpec, ...] = ()
    bus_entries: tuple[BusEntrySpec, ...] = ()
    boxes: tuple[BoxSpec, ...] = ()
    title_block: Optional[TitleBlockSpec] = None


def default_symbol_library() -> dict[str, SymbolDef]:
    """Built-in clean schematic symbols on Capture's 10-unit grid."""
    return {
        "LDO_SOT23_5": SymbolDef(
            name="LDO_SOT23_5",
            refdes_prefix="U",
            default_footprint="SOT-23-5",
            bbox=(0, 0, 80, 70),
            kind="box",
            pin_names_visible=True,
            pin_numbers_visible=True,
            pins=(
                PinDef("1", "VIN", -20, 20, 0, 20, pin_type=7),
                PinDef("2", "GND", 40, 90, 40, 70, pin_type=7),
                PinDef("3", "EN", -20, 50, 0, 50, pin_type=0),
                PinDef("4", "NC", 100, 50, 80, 50, pin_type=4),
                PinDef("5", "VOUT", 100, 20, 80, 20, pin_type=7),
            ),
        ),
        "RES_V": SymbolDef(
            name="RES_V",
            refdes_prefix="R",
            default_footprint="0402R",
            bbox=(0, 0, 20, 30),
            kind="resistor",
            pin_names_visible=False,
            pin_numbers_visible=False,
            pins=(
                PinDef("1", "1", 10, -10, 10, 0, pin_type=4),
                PinDef("2", "2", 10, 40, 10, 30, pin_type=4),
            ),
        ),
        "CAP_V": SymbolDef(
            name="CAP_V",
            refdes_prefix="C",
            default_footprint="0402C",
            bbox=(0, 0, 20, 10),
            kind="capacitor",
            pin_names_visible=False,
            pin_numbers_visible=False,
            pins=(
                PinDef("1", "1", 10, -10, 10, 0, pin_type=4),
                PinDef("2", "2", 10, 20, 10, 10, pin_type=4),
            ),
        ),
    }


def pin_world_point(part: PartSpec, pin: PinDef) -> tuple[int, int]:
    """Compute page hotspot coordinate for a placed part's pin (supports rot 0)."""
    if part.rotation != 0:
        raise SchematicIRError(
            f"Part '{part.ref}' uses unsupported rotation={part.rotation}; use rotation=0 in Phase 1"
        )
    return part.x + pin.hotpt_x, part.y + pin.hotpt_y


def validate_page_ir(page: PageIR) -> list[str]:
    """Validate structural and electrical integrity of a PageIR before XML emission."""
    errors: list[str] = []
    if not page.schematic.strip() or not page.name.strip():
        errors.append("schematic and page name must be non-empty")
    seen_refs: set[str] = set()
    for part in page.parts:
        if not part.ref.strip():
            errors.append("part ref must be non-empty")
            continue
        if part.ref in seen_refs:
            errors.append(f"duplicate reference designator: {part.ref}")
        seen_refs.add(part.ref)
        if not part.footprint.strip():
            errors.append(f"part {part.ref} missing PCB Footprint")
        sym = page.symbols.get(part.symbol)
        if sym is None:
            errors.append(f"part {part.ref} references unknown symbol '{part.symbol}'")
            continue
        sym_pins = {p.number for p in sym.pins}
        for pnum, net in part.pins.items():
            if str(pnum) not in sym_pins:
                errors.append(f"part {part.ref} specifies unknown pin '{pnum}' for symbol '{sym.name}'")
            if not str(net or "").strip():
                errors.append(f"part {part.ref} pin {pnum} has empty net name (use 'NC' for no-connect)")
        missing = sorted(sym_pins - set(part.pins.keys()))
        if missing:
            errors.append(f"part {part.ref} missing net assignment for pin(s): {','.join(missing)}")
    for bus in page.buses:
        if not str(bus.name or "").strip():
            errors.append("bus name must be non-empty")
        if bus.x1 != bus.x2 and bus.y1 != bus.y2:
            errors.append(f"bus '{bus.name}' must be horizontal or vertical")
    for op in page.offpages:
        if not str(op.name or "").strip():
            errors.append("offpage name must be non-empty")
    if errors:
        raise SchematicIRError("; ".join(errors))
    return []


def build_ldo_minimal_power_ir(
    *,
    schematic: str = "Schematic",
    page_name: str = "P01_LDO_3V3",
    vin_net: str = "VCC_5V",
    vout_net: str = "VCC_3V3",
    ldo_value: str = "ME6211C33M5G",
    ldo_footprint: str = "SOT-23-5",
) -> PageIR:
    """Build a clean, canonical 5V -> 3.3V LDO minimal power page IR.

    Topology (6 parts, fully connected on 10-unit Capture grid):
      - U1 (ME6211C33M5G, SOT-23-5): 1=VIN(VCC_5V), 2=GND(GND), 3=EN(LDO_EN), 4=NC, 5=VOUT(VCC_3V3)
      - C1 (10uF/16V, 0805C): input bulk decoupling VIN -> GND
      - C2 (100nF/16V, 0402C): input bypass VIN -> GND
      - R1 (100k, 0402R): EN pull-up resistor VIN -> LDO_EN
      - C3 (10uF/10V, 0805C): output bulk decoupling VOUT -> GND
      - C4 (100nF/16V, 0402C): output bypass VOUT -> GND
    """
    symbols = default_symbol_library()

    # Main rail y=260, ground rail y=400, center U1 at (440, 240)
    # U1 pins: 1(VIN)=(420,260), 3(EN)=(420,290), 2(GND)=(480,330), 5(VOUT)=(540,260), 4(NC)=(540,290)
    parts = (
        PartSpec(
            ref="U1",
            symbol="LDO_SOT23_5",
            value=ldo_value,
            footprint=ldo_footprint,
            pins={
                "1": vin_net,
                "2": "GND",
                "3": "LDO_EN",
                "4": "NC",
                "5": vout_net,
            },
            x=440,
            y=240,
            role="regulator",
            ref_offset=(0, -24),
            val_offset=(0, -11),
        ),
        # Input bulk cap C1: pin1=(220,300), pin2=(220,330)
        PartSpec(
            ref="C1",
            symbol="CAP_V",
            value="10uF/16V",
            footprint="0805C",
            pins={"1": vin_net, "2": "GND"},
            x=210,
            y=310,
            ref_offset=(24, -4),
            val_offset=(24, 8),
        ),
        # Input bypass cap C2: pin1=(290,300), pin2=(290,330)
        PartSpec(
            ref="C2",
            symbol="CAP_V",
            value="100nF/16V",
            footprint="0402C",
            pins={"1": vin_net, "2": "GND"},
            x=280,
            y=310,
            ref_offset=(24, -4),
            val_offset=(24, 8),
        ),
        # EN pull-up R1: pin1=(360,260), pin2=(360,310) -> let's place vertically between y=260 and y=290
        # Wait: RES_V pins are (10,-10) and (10,40), height=50; so place at (350,270) -> pin1=(360,260), pin2=(360,310)
        PartSpec(
            ref="R1",
            symbol="RES_V",
            value="100k",
            footprint="0402R",
            pins={"1": vin_net, "2": "LDO_EN"},
            x=350,
            y=270,
            ref_offset=(22, 4),
            val_offset=(22, 18),
        ),
        # Output bulk cap C3: pin1=(640,300), pin2=(640,330)
        PartSpec(
            ref="C3",
            symbol="CAP_V",
            value="10uF/10V",
            footprint="0805C",
            pins={"1": vout_net, "2": "GND"},
            x=630,
            y=310,
            ref_offset=(24, -4),
            val_offset=(24, 8),
        ),
        # Output bypass cap C4: pin1=(710,300), pin2=(710,330)
        PartSpec(
            ref="C4",
            symbol="CAP_V",
            value="100nF/16V",
            footprint="0402C",
            pins={"1": vout_net, "2": "GND"},
            x=700,
            y=310,
            ref_offset=(24, -4),
            val_offset=(24, 8),
        ),
    )

    wires = (
        # VIN rail: x=170 -> 420 at y=260
        WireSpec(170, 260, 220, 260, vin_net),
        WireSpec(220, 260, 290, 260, vin_net),
        WireSpec(290, 260, 360, 260, vin_net),
        WireSpec(360, 260, 420, 260, vin_net),
        # VIN drops to C1/C2
        WireSpec(220, 260, 220, 300, vin_net),
        WireSpec(290, 260, 290, 300, vin_net),
        # LDO_EN: R1.2=(360,310) -> (400,310) -> (400,290) -> U1.3=(420,290)
        WireSpec(360, 310, 400, 310, "LDO_EN"),
        WireSpec(400, 310, 400, 290, "LDO_EN"),
        WireSpec(400, 290, 420, 290, "LDO_EN"),
        # VOUT rail: U1.5=(540,260) -> 760 at y=260
        WireSpec(540, 260, 640, 260, vout_net),
        WireSpec(640, 260, 710, 260, vout_net),
        WireSpec(710, 260, 760, 260, vout_net),
        # VOUT drops to C3/C4
        WireSpec(640, 260, 640, 300, vout_net),
        WireSpec(710, 260, 710, 300, vout_net),
        # Ground drops to common GND rail at y=390, with 10-unit stub to GND symbol at y=400
        WireSpec(220, 330, 220, 390, "GND"),
        WireSpec(290, 330, 290, 390, "GND"),
        WireSpec(480, 330, 480, 390, "GND"),
        WireSpec(640, 330, 640, 390, "GND"),
        WireSpec(710, 330, 710, 390, "GND"),
        WireSpec(220, 390, 290, 390, "GND"),
        WireSpec(290, 390, 480, 390, "GND"),
        WireSpec(480, 390, 640, 390, "GND"),
        WireSpec(640, 390, 710, 390, "GND"),
        WireSpec(480, 390, 480, 400, "GND"),
    )

    globals_ = (
        GlobalSpec(vin_net, "VCC_BAR", 170, 260),
        GlobalSpec(vout_net, "VCC_BAR", 760, 260),
        GlobalSpec("GND", "GND_POWER", 480, 400),
    )

    aliases = (
        AliasSpec("LDO_EN", 370, 310, 0),
    )

    comments = (
        CommentSpec(
            "3.3V LDO Minimal Power Page (Generated by AirBridge OrCAD Capture Skill - Phase 1)",
            160,
            160,
            780,
            190,
        ),
        CommentSpec(
            "VIN: 5V (C1 10uF + C2 100nF) | EN: 100k pull-up | VOUT: 3.3V (C3 10uF + C4 100nF)",
            160,
            430,
            780,
            460,
        ),
    )

    page = PageIR(
        schematic=schematic,
        name=page_name,
        size_name="B",
        width=15200,
        height=9700,
        parts=parts,
        wires=wires,
        globals=globals_,
        aliases=aliases,
        comments=comments,
        symbols=symbols,
    )
    validate_page_ir(page)
    return page


def expected_pin_map(page: PageIR) -> dict[str, str]:
    """Return expected mapping 'page|ref.pin_num' -> expected net name (excluding NC)."""
    out: dict[str, str] = {}
    for part in page.parts:
        for pnum, net in part.pins.items():
            if net.upper() == "NC":
                continue
            out[f"{page.name}|{part.ref}.{pnum}"] = net
    return out


def reconcile_ir_with_inspect_json(page: PageIR, inspect_data: Mapping[str, Any]) -> dict[str, Any]:
    """Reconcile a PageIR against Host-B ``inspect_dsn`` JSON output.

    Verifies 100% part presence (ref/value/footprint) and pin-to-net linkage.
    When ``pins`` entries have empty net names (Capture 17.2 standalone
    ``GetDesignAndSchematics`` sessions populate wire ``GetNetName`` rather than
    pin ``GetNet->GetName``), falls back to verifying every pin hotspot against
    actual Capture-resolved wire endpoints in ``wires`` and checks NC pins are
    not shorted to any wire.
    """
    actual_parts: dict[str, tuple[str, str]] = {}
    for entry in inspect_data.get("parts", []):
        # Format: "page|ref|val|fp|x,y|rot"
        segs = str(entry).split("|")
        if len(segs) >= 4 and segs[0] == page.name:
            actual_parts[segs[1]] = (segs[2], segs[3])

    actual_pins: dict[str, str] = {}
    for entry in inspect_data.get("pins", []):
        # Format: "page|ref.pin=net"
        left, sep, net = str(entry).partition("=")
        if sep and left.startswith(page.name + "|"):
            actual_pins[left] = net

    wire_nets_at_pt: dict[str, set[str]] = {}
    for entry in inspect_data.get("wires", []):
        # Format: "page|x1,y1->x2,y2|net"
        segs = str(entry).split("|")
        if len(segs) == 3 and segs[0] == page.name:
            s_pt, arrow, e_pt = segs[1].partition("->")
            if arrow:
                for pt in (s_pt, e_pt):
                    wire_nets_at_pt.setdefault(pt, set()).add(segs[2])

    has_direct_pin_nets = any(bool(v) for v in actual_pins.values())
    mode = "direct_pin_net" if has_direct_pin_nets else ("wire_hotspot" if wire_nets_at_pt else "direct_pin_net")

    missing_parts: list[str] = []
    part_mismatches: list[dict[str, str]] = []
    for part in page.parts:
        got = actual_parts.get(part.ref)
        if got is None:
            missing_parts.append(part.ref)
        elif got != (part.value, part.footprint):
            part_mismatches.append(
                {
                    "ref": part.ref,
                    "expected_value": part.value,
                    "actual_value": got[0],
                    "expected_footprint": part.footprint,
                    "actual_footprint": got[1],
                }
            )

    exp_pins = expected_pin_map(page)
    pin_mismatches: list[dict[str, str]] = []
    nc_violations: list[dict[str, str]] = []

    if mode == "wire_hotspot":
        for part in page.parts:
            sym = page.symbols.get(part.symbol)
            if sym is None:
                continue
            for pin in sym.pins:
                exp_net = part.pins[pin.number]
                wx, wy = pin_world_point(part, pin)
                pt_key = f"{wx},{wy}"
                got_nets = sorted(wire_nets_at_pt.get(pt_key, set()))
                if exp_net.upper() == "NC":
                    if got_nets:
                        nc_violations.append({"pin": f"{page.name}|{part.ref}.{pin.number}", "nets": ",".join(got_nets)})
                elif got_nets != [exp_net]:
                    pin_mismatches.append(
                        {
                            "pin": f"{page.name}|{part.ref}.{pin.number}",
                            "expected_net": exp_net,
                            "actual_net": ",".join(got_nets),
                        }
                    )
    else:
        for key, exp_net in sorted(exp_pins.items()):
            got_net = actual_pins.get(key)
            if got_net != exp_net:
                pin_mismatches.append(
                    {
                        "pin": key,
                        "expected_net": exp_net,
                        "actual_net": "" if got_net is None else got_net,
                    }
                )

    extra_parts = sorted(set(actual_parts.keys()) - {p.ref for p in page.parts})
    ok = not missing_parts and not extra_parts and not part_mismatches and not pin_mismatches and not nc_violations
    return {
        "ok": ok,
        "mode": mode,
        "page": page.name,
        "expected_part_count": len(page.parts),
        "actual_part_count": len(actual_parts),
        "missing_parts": missing_parts,
        "extra_parts": extra_parts,
        "part_mismatches": part_mismatches,
        "expected_pin_count": len(exp_pins),
        "pin_mismatches": pin_mismatches,
        "nc_violations": nc_violations,
    }
