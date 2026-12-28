# -*- coding: utf-8 -*-
"""Declarative JSON netlist auto-layout & Manhattan routing planner for Capture IR.

Allows an LLM to specify circuits purely as logical components + net connections
(without hand-calculating coordinates).  Uses exact symbol ``bbox`` and pin
hotspots from a ``CacheSymbolLibrary`` (or built-in symbols) to place components
on Capture's 10-unit grid, align shunt/decoupling branches between rail and GND,
compute collision-free label offsets, and emit orthogonal wires + net aliases.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from schematic_ir import (
    AliasSpec,
    CommentSpec,
    GlobalSpec,
    OffPageSpec,
    PageIR,
    PartSpec,
    PinDef,
    SchematicIRError,
    SymbolDef,
    WireSpec,
    pin_world_point,
    validate_page_ir,
)
from schematic_library import CacheSymbolLibrary


def _snap(val: int, grid: int = 10) -> int:
    return int(round(val / grid) * grid)


def _is_gnd_net(net: str) -> bool:
    u = net.strip().upper()
    return u in ("GND", "AGND", "DGND", "PGND", "VSS") or u.startswith("GND_")


def _is_power_net(net: str, power_nets: set[str]) -> bool:
    if net in power_nets:
        return True
    u = net.strip().upper()
    return u.startswith(("VCC", "VDD", "AVDD", "DVDD", "VIN", "VOUT")) and not _is_gnd_net(net)


def _sym_w(sym: SymbolDef) -> int:
    return sym.bbox[2] - sym.bbox[0]


def _sym_h(sym: SymbolDef) -> int:
    return sym.bbox[3] - sym.bbox[1]


def _two_pin_vertical_order(sym: SymbolDef) -> tuple[PinDef, PinDef]:
    """Return ``(top_pin, bottom_pin)`` for a 2-pin vertical symbol."""
    p0, p1 = sym.pins[0], sym.pins[1]
    return (p0, p1) if p0.hotpt_y <= p1.hotpt_y else (p1, p0)


def _two_pin_horizontal_order(sym: SymbolDef) -> tuple[PinDef, PinDef]:
    """Return ``(left_pin, right_pin)`` for a 2-pin horizontal symbol."""
    p0, p1 = sym.pins[0], sym.pins[1]
    return (p0, p1) if p0.hotpt_x <= p1.hotpt_x else (p1, p0)


def _is_vertical_sym(sym: SymbolDef) -> bool:
    if len(sym.pins) != 2:
        return False
    dx = abs(sym.pins[1].hotpt_x - sym.pins[0].hotpt_x)
    dy = abs(sym.pins[1].hotpt_y - sym.pins[0].hotpt_y)
    return dy >= dx


def _ortho_wire(x1: int, y1: int, x2: int, y2: int, net: str) -> list[WireSpec]:
    """Return 0, 1, or 2 axis-aligned wire segments connecting (x1,y1) -> (x2,y2)."""
    if (x1, y1) == (x2, y2):
        return []
    if x1 == x2 or y1 == y2:
        return [WireSpec(x1, y1, x2, y2, net)]
    return [WireSpec(x1, y1, x2, y1, net), WireSpec(x2, y1, x2, y2, net)]


def _merge_collinear_segments(wires: Sequence[WireSpec]) -> list[WireSpec]:
    """Deduplicate identical segments while keeping exact orthogonal topology."""
    seen: set[tuple[int, int, int, int, str]] = set()
    out: list[WireSpec] = []
    for w in wires:
        if (w.x1, w.y1) == (w.x2, w.y2):
            continue
        a, b = ((w.x1, w.y1), (w.x2, w.y2))
        if a > b:
            a, b = b, a
        key = (a[0], a[1], b[0], b[1], w.net)
        if key in seen:
            continue
        seen.add(key)
        out.append(WireSpec(a[0], a[1], b[0], b[1], w.net))
    return out


def layout_power_module_json(
    spec: Mapping[str, Any],
    library: CacheSymbolLibrary,
    *,
    origin_x: int = 200,
    rail_y: int = 280,
    gnd_y: int = 480,
    branch_pitch: int = 80,
) -> PageIR:
    """Auto-place & route a declarative power-module JSON netlist into a ``PageIR``.

    Expected JSON structure::

        {
          "schematic": "Schematic",
          "page_name": "P01_BUCK_3V3",
          "size_name": "B",
          "vin_net": "VCC_5V",
          "vout_net": "VCC_3V3",
          "gnd_net": "GND",
          "core_ref": "U1",
          "comments": ["Title line", "Notes line"],
          "parts": [
            {"ref": "U1", "symbol": "ET3417_SOT23-5_U2", "value": "ET3417",
             "footprint": "SOT-23-5", "pins": {"1": "EN", "2": "GND", "3": "SW", "4": "VCC_5V", "5": "FB"}},
            ...
          ]
        }
    """
    schematic = str(spec.get("schematic") or "Schematic")
    page_name = str(spec.get("page_name") or "P01_AUTO")
    size_name = str(spec.get("size_name") or "B")
    vin_net = str(spec.get("vin_net") or "VCC_5V")
    vout_net = str(spec.get("vout_net") or "VCC_3V3")
    gnd_net = str(spec.get("gnd_net") or "GND")
    power_nets = {vin_net, vout_net}
    raw_parts = list(spec.get("parts") or [])
    if not raw_parts:
        raise SchematicIRError("layout spec must include at least one part")

    core_ref = str(spec.get("core_ref") or "")
    if not core_ref:
        # Pick the part with the highest pin count as the core anchor
        core_ref = max(raw_parts, key=lambda p: len(p.get("pins") or {}))["ref"]

    # Collect SymbolDefs strictly from the real CacheSymbolLibrary
    symbols: dict[str, SymbolDef] = {}
    for rp in raw_parts:
        sname = str(rp["symbol"])
        if sname not in symbols:
            symbols[sname] = library.get_symbol_def(sname)

    core_raw = next((rp for rp in raw_parts if rp["ref"] == core_ref), None)
    if core_raw is None:
        raise SchematicIRError(f"core_ref not found in parts: {core_ref}")
    core_sym = symbols[core_raw["symbol"]]

    # Classify non-core 2-pin parts cleanly into input/output shunts, series, pull-ups, and dividers
    in_shunts: list[dict[str, Any]] = []
    out_shunts: list[dict[str, Any]] = []
    series_out: list[dict[str, Any]] = []
    series_in: list[dict[str, Any]] = []
    in_pullups: list[dict[str, Any]] = []
    out_div_top: list[dict[str, Any]] = []
    out_div_bot: list[dict[str, Any]] = []
    extras: list[dict[str, Any]] = []

    core_pin_nets = {str(v) for v in core_raw["pins"].values() if str(v).upper() != "NC"}
    sw_nets: set[str] = set()
    for p in core_sym.pins:
        net = str(core_raw["pins"].get(p.number, ""))
        if p.name.upper() in ("SW", "LX", "PH") and net and net.upper() != "NC":
            sw_nets.add(net)

    for rp in raw_parts:
        if rp["ref"] == core_ref:
            continue
        sym = symbols[rp["symbol"]]
        nets = [str(rp["pins"].get(p.number, "")) for p in sym.pins]
        net_set = set(nets)
        if len(sym.pins) != 2:
            extras.append(rp)
            continue
        # Shunt to GND
        if gnd_net in net_set:
            other = next((n for n in nets if n != gnd_net), "")
            if other == vin_net:
                in_shunts.append(rp)
            elif other == vout_net:
                out_shunts.append(rp)
            elif other in core_pin_nets and not _is_power_net(other, power_nets):
                out_div_bot.append(rp)
            else:
                extras.append(rp)
            continue
        # Series inductor / ferrite bead on SW -> VOUT or VIN -> core
        if not _is_vertical_sym(sym):
            if (net_set & sw_nets) and (vout_net in net_set):
                series_out.append(rp)
                continue
            if vin_net in net_set:
                series_in.append(rp)
                continue
        # Pull-up / divider top resistor connected to VIN or VOUT
        if vin_net in net_set and (net_set & core_pin_nets):
            in_pullups.append(rp)
            continue
        if vout_net in net_set and (net_set & core_pin_nets):
            out_div_top.append(rp)
            continue
        extras.append(rp)

    placed: dict[str, PartSpec] = {}
    wires: list[WireSpec] = []
    aliases: list[AliasSpec] = []
    globals_: list[GlobalSpec] = []

    def place_shunt_branch(rp: dict[str, Any], cx: int, top_rail_y: int, top_net: str) -> None:
        sym = symbols[rp["symbol"]]
        top_pin, bot_pin = _two_pin_vertical_order(sym)
        # Align top_pin hotspot x with cx, and place symbol cleanly below rail_y
        px = _snap(cx - top_pin.hotpt_x)
        py = _snap(top_rail_y + 40 - top_pin.hotpt_y)
        part = PartSpec(
            ref=rp["ref"],
            symbol=sym.name,
            value=str(rp["value"]),
            footprint=str(rp["footprint"]),
            pins={k: str(v) for k, v in rp["pins"].items()},
            x=px,
            y=py,
            ref_offset=(_sym_w(sym) + 8, max(0, _sym_h(sym) // 2 - 8)),
            val_offset=(_sym_w(sym) + 8, max(12, _sym_h(sym) // 2 + 4)),
        )
        placed[part.ref] = part
        tp = pin_world_point(part, top_pin)
        bp = pin_world_point(part, bot_pin)
        wires.extend(_ortho_wire(tp[0], top_rail_y, tp[0], tp[1], top_net))
        wires.extend(_ortho_wire(bp[0], bp[1], bp[0], gnd_y, gnd_net))

    # --- 1. Left side: VIN global -> input series (if any) -> input shunts -> EN pull-up ---
    cur_x = _snap(origin_x)
    vin_global_x = cur_x
    globals_.append(GlobalSpec(vin_net, "VCC_BAR", vin_global_x, rail_y))
    cur_x += 50

    for rp in series_in:
        sym = symbols[rp["symbol"]]
        lp, rp_pin = _two_pin_horizontal_order(sym)
        px = _snap(cur_x - lp.hotpt_x)
        py = _snap(rail_y - lp.hotpt_y)
        part = PartSpec(
            ref=rp["ref"],
            symbol=sym.name,
            value=str(rp["value"]),
            footprint=str(rp["footprint"]),
            pins={k: str(v) for k, v in rp["pins"].items()},
            x=px,
            y=py,
            ref_offset=(0, -24),
            val_offset=(0, -11),
        )
        placed[part.ref] = part
        lpt = pin_world_point(part, lp)
        rpt = pin_world_point(part, rp_pin)
        wires.extend(_ortho_wire(vin_global_x, rail_y, lpt[0], lpt[1], str(rp["pins"][lp.number])))
        cur_x = rpt[0] + 40

    in_rail_xs: list[int] = [vin_global_x]
    for rp in in_shunts:
        place_shunt_branch(rp, cur_x, rail_y, vin_net)
        in_rail_xs.append(cur_x)
        cur_x += branch_pitch

    for rp in in_pullups:
        sym = symbols[rp["symbol"]]
        top_pin, bot_pin = _two_pin_vertical_order(sym)
        # Ensure the pin connected to vin_net is on top (use rotation 0 if already top)
        if str(rp["pins"].get(top_pin.number, "")) != vin_net:
            top_pin, bot_pin = bot_pin, top_pin
        px = _snap(cur_x - top_pin.hotpt_x)
        py = _snap(rail_y + 30 - top_pin.hotpt_y)
        part = PartSpec(
            ref=rp["ref"],
            symbol=sym.name,
            value=str(rp["value"]),
            footprint=str(rp["footprint"]),
            pins={k: str(v) for k, v in rp["pins"].items()},
            x=px,
            y=py,
            ref_offset=(_sym_w(sym) + 8, max(0, _sym_h(sym) // 2 - 8)),
            val_offset=(_sym_w(sym) + 8, max(12, _sym_h(sym) // 2 + 4)),
        )
        placed[part.ref] = part
        tp = pin_world_point(part, top_pin)
        bp = pin_world_point(part, bot_pin)
        sig_net = str(rp["pins"][bot_pin.number])
        wires.extend(_ortho_wire(tp[0], rail_y, tp[0], tp[1], vin_net))
        in_rail_xs.append(tp[0])
        # Route short horizontal stub to the right and label with Alias if connected to core
        aliases.append(AliasSpec(sig_net, bp[0] + 20, bp[1], 0))
        wires.extend(_ortho_wire(bp[0], bp[1], bp[0] + 50, bp[1], sig_net))
        cur_x += branch_pitch

    # --- 2. Core IC placed cleanly aligned so its primary VIN pin lines up with rail_y ---
    in_pin = next(
        (p for p in core_sym.pins if str(core_raw["pins"].get(p.number, "")) == vin_net),
        core_sym.pins[0],
    )
    core_x = _snap(cur_x + 40)
    core_y = _snap(rail_y - in_pin.hotpt_y)
    core_part = PartSpec(
        ref=core_raw["ref"],
        symbol=core_sym.name,
        value=str(core_raw["value"]),
        footprint=str(core_raw["footprint"]),
        pins={k: str(v) for k, v in core_raw["pins"].items()},
        x=core_x,
        y=core_y,
        role="core",
        ref_offset=(0, -24),
        val_offset=(0, -11),
    )
    placed[core_part.ref] = core_part

    in_pt = pin_world_point(core_part, in_pin)
    in_rail_xs.append(in_pt[0])
    # Connect input VIN rail cleanly across all branch X positions
    in_rail_xs_sorted = sorted(set(in_rail_xs))
    for x1, x2 in zip(in_rail_xs_sorted, in_rail_xs_sorted[1:]):
        wires.append(WireSpec(x1, rail_y, x2, rail_y, vin_net))

    # Ground pin(s) on core IC -> drop directly to gnd_y
    gnd_xs: list[int] = [pin_world_point(placed[rp["ref"]], _two_pin_vertical_order(symbols[rp["symbol"]])[1])[0] for rp in in_shunts]
    for p in core_sym.pins:
        pnet = str(core_raw["pins"].get(p.number, ""))
        if pnet.upper() == "NC":
            continue
        pt = pin_world_point(core_part, p)
        if pnet == gnd_net:
            wires.extend(_ortho_wire(pt[0], pt[1], pt[0], gnd_y, gnd_net))
            gnd_xs.append(pt[0])
        elif p.hotpt_x <= 0 and pnet != vin_net:
            # Left-side signal pin (e.g. EN): short horizontal stub + Alias
            stub_x = pt[0] - 50
            wires.append(WireSpec(stub_x, pt[1], pt[0], pt[1], pnet))
            aliases.append(AliasSpec(pnet, stub_x + 10, pt[1], 0))
        elif p.hotpt_x >= _sym_w(core_sym) and pnet not in sw_nets and pnet != vout_net:
            # Right-side feedback/signal pin (e.g. FB): short horizontal stub + Alias
            stub_x = pt[0] + 60
            wires.append(WireSpec(pt[0], pt[1], stub_x, pt[1], pnet))
            aliases.append(AliasSpec(pnet, pt[0] + 10, pt[1], 0))

    # --- 3. Right side: series inductor (SW -> VOUT) -> output shunts -> FB divider -> VOUT global ---
    out_x = _snap(core_part.x + _sym_w(core_sym) + 90)
    out_rail_xs: list[int] = []
    if series_out:
        rp = series_out[0]
        sym = symbols[rp["symbol"]]
        lp, rp_pin = _two_pin_horizontal_order(sym)
        sw_pin = next(
            (p for p in core_sym.pins if str(core_raw["pins"].get(p.number, "")) in sw_nets),
            None,
        )
        sw_pt = pin_world_point(core_part, sw_pin) if sw_pin is not None else (core_part.x + _sym_w(core_sym) + 20, rail_y)
        px = _snap(out_x - lp.hotpt_x)
        py = _snap(rail_y - lp.hotpt_y)
        l_part = PartSpec(
            ref=rp["ref"],
            symbol=sym.name,
            value=str(rp["value"]),
            footprint=str(rp["footprint"]),
            pins={k: str(v) for k, v in rp["pins"].items()},
            x=px,
            y=py,
            ref_offset=(0, -30),
            val_offset=(0, -18),
        )
        placed[l_part.ref] = l_part
        lpt = pin_world_point(l_part, lp)
        rpt = pin_world_point(l_part, rp_pin)
        sw_net = str(rp["pins"][lp.number])
        wires.extend(_ortho_wire(sw_pt[0], sw_pt[1], lpt[0], lpt[1], sw_net))
        if sw_pt[0] < lpt[0]:
            aliases.append(AliasSpec(sw_net, sw_pt[0] + 10, sw_pt[1], 0))
        out_rail_xs.append(rpt[0])
        out_x = rpt[0] + 60
    else:
        vout_pin = next(
            (p for p in core_sym.pins if str(core_raw["pins"].get(p.number, "")) == vout_net),
            None,
        )
        if vout_pin is not None:
            vp = pin_world_point(core_part, vout_pin)
            out_rail_xs.append(vp[0])
            out_x = vp[0] + 60

    for rp in out_shunts:
        place_shunt_branch(rp, out_x, rail_y, vout_net)
        out_rail_xs.append(out_x)
        gnd_xs.append(out_x)
        out_x += branch_pitch

    # Feedback divider column: top resistor (VOUT -> FB) directly above bottom resistor (FB -> GND)
    for idx, rp_top in enumerate(out_div_top):
        col_x = out_x
        sym_t = symbols[rp_top["symbol"]]
        t_top, t_bot = _two_pin_vertical_order(sym_t)
        if str(rp_top["pins"].get(t_top.number, "")) != vout_net:
            t_top, t_bot = t_bot, t_top
        px_t = _snap(col_x - t_top.hotpt_x)
        py_t = _snap(rail_y + 30 - t_top.hotpt_y)
        part_t = PartSpec(
            ref=rp_top["ref"],
            symbol=sym_t.name,
            value=str(rp_top["value"]),
            footprint=str(rp_top["footprint"]),
            pins={k: str(v) for k, v in rp_top["pins"].items()},
            x=px_t,
            y=py_t,
            ref_offset=(_sym_w(sym_t) + 8, max(0, _sym_h(sym_t) // 2 - 8)),
            val_offset=(_sym_w(sym_t) + 8, max(12, _sym_h(sym_t) // 2 + 4)),
        )
        placed[part_t.ref] = part_t
        tp_w = pin_world_point(part_t, t_top)
        bp_w = pin_world_point(part_t, t_bot)
        mid_net = str(rp_top["pins"][t_bot.number])
        wires.extend(_ortho_wire(tp_w[0], rail_y, tp_w[0], tp_w[1], vout_net))
        out_rail_xs.append(tp_w[0])

        # Find matching bottom resistor sharing mid_net
        rp_bot = next(
            (r for r in out_div_bot if mid_net in {str(v) for v in r["pins"].values()}),
            None,
        )
        if rp_bot is not None:
            out_div_bot.remove(rp_bot)
            sym_b = symbols[rp_bot["symbol"]]
            b_top, b_bot = _two_pin_vertical_order(sym_b)
            if str(rp_bot["pins"].get(b_bot.number, "")) != gnd_net:
                b_top, b_bot = b_bot, b_top
            px_b = _snap(col_x - b_top.hotpt_x)
            py_b = _snap(bp_w[1] + 30 - b_top.hotpt_y)
            part_b = PartSpec(
                ref=rp_bot["ref"],
                symbol=sym_b.name,
                value=str(rp_bot["value"]),
                footprint=str(rp_bot["footprint"]),
                pins={k: str(v) for k, v in rp_bot["pins"].items()},
                x=px_b,
                y=py_b,
                ref_offset=(_sym_w(sym_b) + 8, max(0, _sym_h(sym_b) // 2 - 8)),
                val_offset=(_sym_w(sym_b) + 8, max(12, _sym_h(sym_b) // 2 + 4)),
            )
            placed[part_b.ref] = part_b
            bt_w = pin_world_point(part_b, b_top)
            bb_w = pin_world_point(part_b, b_bot)
            mid_y = _snap((bp_w[1] + bt_w[1]) // 2)
            wires.extend(_ortho_wire(bp_w[0], bp_w[1], bt_w[0], bt_w[1], mid_net))
            wires.append(WireSpec(col_x, mid_y, col_x + 50, mid_y, mid_net))
            aliases.append(AliasSpec(mid_net, col_x + 10, mid_y, 0))
            wires.extend(_ortho_wire(bb_w[0], bb_w[1], bb_w[0], gnd_y, gnd_net))
            gnd_xs.append(bb_w[0])
        else:
            wires.append(WireSpec(bp_w[0], bp_w[1], bp_w[0] + 50, bp_w[1], mid_net))
            aliases.append(AliasSpec(mid_net, bp_w[0] + 10, bp_w[1], 0))
        out_x += branch_pitch

    # Any leftover GND shunts placed to the right
    for rp in out_div_bot:
        place_shunt_branch(rp, out_x, rail_y, str(next(iter(rp["pins"].values()))))
        gnd_xs.append(out_x)
        out_x += branch_pitch

    # Output rail + VCC_3V3 global bar
    vout_global_x = out_x
    globals_.append(GlobalSpec(vout_net, "VCC_BAR", vout_global_x, rail_y))
    out_rail_xs.append(vout_global_x)
    out_rail_xs_sorted = sorted(set(out_rail_xs))
    for x1, x2 in zip(out_rail_xs_sorted, out_rail_xs_sorted[1:]):
        wires.append(WireSpec(x1, rail_y, x2, rail_y, vout_net))

    # Common GND rail + 10-unit drop stub to GND_POWER symbol under the core IC
    gnd_xs_sorted = sorted(set(gnd_xs))
    for x1, x2 in zip(gnd_xs_sorted, gnd_xs_sorted[1:]):
        wires.append(WireSpec(x1, gnd_y, x2, gnd_y, gnd_net))
    gnd_anchor_x = pin_world_point(core_part, next(p for p in core_sym.pins if str(core_raw["pins"].get(p.number, "")) == gnd_net))[0]
    wires.append(WireSpec(gnd_anchor_x, gnd_y, gnd_anchor_x, gnd_y + 10, gnd_net))
    globals_.append(GlobalSpec(gnd_net, "GND_POWER", gnd_anchor_x, gnd_y + 10))

    raw_comments = list(spec.get("comments") or [])
    comments = []
    if raw_comments:
        comments.append(CommentSpec(str(raw_comments[0]), origin_x, rail_y - 120, vout_global_x + 40, rail_y - 90))
    for ci, text in enumerate(raw_comments[1:]):
        y0 = gnd_y + 50 + ci * 28
        comments.append(CommentSpec(str(text), origin_x, y0, vout_global_x + 40, y0 + 24))

    page = PageIR(
        schematic=schematic,
        name=page_name,
        size_name=size_name,
        width=15200,
        height=9700,
        symbols=symbols,
        parts=tuple(placed[rp["ref"]] for rp in raw_parts if rp["ref"] in placed),
        wires=tuple(_merge_collinear_segments(wires)),
        globals=tuple(globals_),
        aliases=tuple(aliases),
        comments=tuple(comments),
    )
    validate_page_ir(page)
    return page


def layout_chip_fanout_page(
    spec: Mapping[str, Any],
    *,
    symbols: Mapping[str, SymbolDef],
    stub_len: int = 40,
) -> PageIR:
    """Lay out a high-pin-count / Multi-part IC bank using Stub + NetLabel/Off-Page fanout.

    Avoids long cross-sheet Manhattan wire spaghetti on RK3588-scale chips
    (e.g. U7A–U7G, CON1A–CON1D):
      - Power / ground pins get a short stub + ``GlobalSpec`` (``VCC_BAR`` / ``GND_POWER``).
      - Nets listed in ``offpage_nets`` get a short stub + ``OffPageSpec``.
      - Other signal nets get a short stub + ``AliasSpec``.
      - ``NC`` pins receive no stub and remain cleanly unconnected.
    """
    schematic = str(spec.get("schematic") or "Schematic")
    page_name = str(spec.get("page_name") or "P01_CHIP_BANK")
    size_name = str(spec.get("size_name") or "B")
    width = int(spec.get("width") or 15200)
    height = int(spec.get("height") or 9700)
    part_raw = dict(spec.get("part") or {})
    ref = str(part_raw.get("ref") or "").strip()
    sym_name = str(part_raw.get("symbol") or "").strip()
    if not ref or sym_name not in symbols:
        raise SchematicIRError(f"chip_fanout requires valid part ref and symbol in symbols: {ref!r}, {sym_name!r}")
    sym = symbols[sym_name]
    cx = _snap(int(part_raw.get("x") or 4000))
    cy = _snap(int(part_raw.get("y") or 3000))
    rot = int(part_raw.get("rotation") or 0)
    pin_map = {str(k).strip(): str(v).strip() for k, v in (part_raw.get("pins") or {}).items()}
    offpage_nets = {str(n).strip() for n in (spec.get("offpage_nets") or ()) if str(n).strip()}
    power_nets = {str(n).strip() for n in (spec.get("power_nets") or ()) if str(n).strip()}
    stub = _snap(max(20, int(stub_len)))

    part = PartSpec(
        ref=ref,
        symbol=sym_name,
        value=str(part_raw.get("value") or sym_name),
        footprint=str(part_raw.get("footprint") or sym.default_footprint),
        pins=pin_map,
        x=cx,
        y=cy,
        rotation=rot,
        role="chip_bank",
        ref_offset=(0, -20),
        val_offset=(0, _sym_h(sym) + 20),
    )

    bx1, by1, bx2, by2 = sym.bbox
    mid_x = (bx1 + bx2) / 2.0
    mid_y = (by1 + by2) / 2.0
    wires: list[WireSpec] = []
    globals_: list[GlobalSpec] = []
    offpages: list[OffPageSpec] = []
    aliases: list[AliasSpec] = []

    for pin in sym.pins:
        net = pin_map.get(pin.number, "NC")
        if not net or net.upper() == "NC":
            continue
        wx, wy = pin_world_point(part, pin)
        # Determine outward direction from pin hotspot relative to symbol bbox center.
        dx = pin.hotpt_x - mid_x
        dy = pin.hotpt_y - mid_y
        if abs(pin.hotpt_x - bx1) <= abs(pin.hotpt_x - bx2) and abs(dx) >= abs(dy):
            ex, ey, out_dir = wx - stub, wy, "left"
        elif abs(dx) >= abs(dy):
            ex, ey, out_dir = wx + stub, wy, "right"
        elif dy <= 0:
            ex, ey, out_dir = wx, wy - stub, "up"
        else:
            ex, ey, out_dir = wx, wy + stub, "down"

        wires.append(WireSpec(wx, wy, ex, ey, net))
        if _is_gnd_net(net):
            globals_.append(GlobalSpec(net, "GND_POWER", ex, ey))
        elif _is_power_net(net, power_nets):
            globals_.append(GlobalSpec(net, "VCC_BAR", ex, ey))
        elif net in offpage_nets:
            sym_op = "OFFPAGELEFT-L" if out_dir == "left" else "OFFPAGELEFT-R"
            offpages.append(OffPageSpec(net, ex, ey, symbol_name=sym_op))
        else:
            aliases.append(AliasSpec(net, ex, ey, rotation=0 if out_dir in ("left", "right") else 90))

    raw_comments = list(spec.get("comments") or [])
    comments = tuple(
        CommentSpec(str(text), cx, cy - 100 - idx * 28, cx + max(200, _sym_w(sym)), cy - 72 - idx * 28)
        for idx, text in enumerate(raw_comments)
    )
    page = PageIR(
        schematic=schematic,
        name=page_name,
        size_name=size_name,
        width=width,
        height=height,
        parts=(part,),
        wires=tuple(wires),
        globals=tuple(globals_),
        aliases=tuple(aliases),
        comments=comments,
        symbols={sym_name: sym},
        offpages=tuple(offpages),
    )
    validate_page_ir(page)
    return page
