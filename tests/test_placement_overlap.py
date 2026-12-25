"""Auto-placement by footprint size, and overlapping parts reported (finding 16)."""

from __future__ import annotations

import itertools

from src.ai.parser import validate_circuit
from src.ai.schemas import CircuitSpec, ComponentSpec, NetSpec, PinRef, PinSpec
from src.pcb.dfm import DFMEngine, DFMSeverity
from src.pcb.generator import Board, BoardOutline, Pad, PCBGenerator, PlacedComponent, placed_extent


def _pins(n):
    return [PinSpec(number=str(i + 1), name=str(i + 1)) for i in range(n)]


def _overlaps(board):
    boxes = [(c.ref, placed_extent(c, margin_mm=0.0)) for c in board.components]
    return [(a, b) for (a, ba), (b, bb) in itertools.combinations(boxes, 2)
            if ba[0] < bb[2] and bb[0] < ba[2] and ba[1] < bb[3] and bb[1] < ba[3]]


def test_large_parts_no_longer_overlap_after_auto_placement():
    # Two 38-pin parts used to land 25 mm apart while each spans 45.7 mm
    comps = [ComponentSpec(ref=f"U{i}", value="IC", package="", pins=_pins(38)) for i in range(1, 3)]
    comps += [ComponentSpec(ref=f"R{i}", value="1k", package="0805", pins=_pins(2)) for i in range(1, 9)]
    comps += [ComponentSpec(ref="U9", value="MCU", package="LQFP-48", pins=_pins(48), rotation_deg=90)]
    spec, _ = validate_circuit(CircuitSpec(name="t", components=comps, nets=[
        NetSpec(name="GND", connections=[PinRef(ref="U1", pin="1"), PinRef(ref="R1", pin="1")])]))
    board = PCBGenerator(spec).generate()
    assert _overlaps(board) == []
    assert [i for i in DFMEngine(board)._check_component_spacing() if i.title == "Components overlap"] == []


def test_auto_placement_starts_below_already_placed_parts():
    comps = [ComponentSpec(ref="J1", value="hdr", package="PinHeader_1x10_P2.54mm",
                           pins=_pins(10), x_mm=10, y_mm=10),
             ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2))]
    spec, _ = validate_circuit(CircuitSpec(name="t", components=comps, nets=[
        NetSpec(name="N", connections=[PinRef(ref="J1", pin="1"), PinRef(ref="R1", pin="1")])]))
    assert _overlaps(PCBGenerator(spec).generate()) == []
    assert spec.get_component("R1").y_mm > 10 + 9 * 2.54


def test_overlapping_parts_are_a_critical_issue():
    board = Board(outline=BoardOutline(width_mm=50, height_mm=50), components=[
        PlacedComponent(ref="U1", x_mm=10, y_mm=10, pads=[Pad(x_mm=10, y_mm=10, width_mm=4, height_mm=4)]),
        PlacedComponent(ref="U2", x_mm=12, y_mm=10, pads=[Pad(x_mm=12, y_mm=10, width_mm=4, height_mm=4)]),
    ])
    issues = DFMEngine(board)._check_component_spacing()
    assert len(issues) == 1
    assert issues[0].title == "Components overlap" and issues[0].severity == DFMSeverity.CRITICAL


def test_smd_parts_on_opposite_sides_may_share_space():
    board = Board(outline=BoardOutline(width_mm=50, height_mm=50), components=[
        PlacedComponent(ref="C1", x_mm=10, y_mm=10, layer="F.Cu",
                        pads=[Pad(x_mm=10, y_mm=10, width_mm=1, height_mm=1)]),
        PlacedComponent(ref="C2", x_mm=10, y_mm=10, layer="B.Cu",
                        pads=[Pad(x_mm=10, y_mm=10, width_mm=1, height_mm=1)]),
    ])
    assert DFMEngine(board)._check_component_spacing() == []
