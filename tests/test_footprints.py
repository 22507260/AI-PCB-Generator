"""Tests for built-in footprint pads, rotation and their use in export/DRC."""

from __future__ import annotations

import re

import pytest

from src.ai.parser import validate_circuit
from src.ai.schemas import (
    CircuitSpec,
    ComponentSpec,
    FootprintSpec,
    NetSpec,
    PadSpec,
    PinRef,
    PinSpec,
)
from src.pcb import footprints
from src.pcb.exporter import export_gerber, export_kicad_pcb
from src.pcb.generator import PCBGenerator, pad_edge_gap, pad_local_offset
from src.pcb.manufacturing import estimate_cost
from src.pcb.rules import DRCEngine


def _pins(n):
    return [PinSpec(number=str(i + 1), name=str(i + 1)) for i in range(n)]


def _board(*comps, nets=()):
    spec = CircuitSpec(name="t", components=list(comps), nets=list(nets))
    return PCBGenerator(spec).generate()


# ── Library lookups ────────────────────────────────────────────────────

@pytest.mark.parametrize("package,footprint,pins,count,drilled", [
    ("0805", "", 2, 2, False),
    ("", "Resistor_SMD:R_0805_2012Metric", 2, 2, False),
    ("LED_0805", "", 2, 2, False),
    ("0603", "", 2, 2, False),
    ("SOT-23", "Package_TO_SOT_SMD:SOT-23", 3, 3, False),
    ("SOT-223", "Package_TO_SOT_SMD:SOT-223-3_TabPin2", 3, 4, False),
    ("SOIC-8", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", 8, 8, False),
    ("TQFP-32", "Package_QFP:TQFP-32_7x7mm_P0.8mm", 32, 32, False),
    ("LQFP-48", "Package_QFP:LQFP-48_7x7mm_P0.5mm", 48, 48, False),
    ("DIP-8", "", 8, 8, True),
    ("TO-220-3", "Package_TO_SOT_THT:TO-220-3_Vertical", 3, 3, True),
    ("PinHeader_1x02_P2.54mm", "", 2, 2, True),
])
def test_known_packages(package, footprint, pins, count, drilled):
    pads = footprints.lookup(package, footprint, pins)
    assert pads is not None and len(pads) == count
    assert all((p.drill_mm > 0) == drilled for p in pads)


def test_unknown_or_mismatched_packages_return_none():
    assert footprints.lookup("WEIRD-PKG", "", 2) is None
    assert footprints.lookup("SOIC-8", "", 14) is None  # pin count mismatch
    assert footprints.lookup("0805", "", 3) is None


def test_0805_matches_kicad_geometry():
    p1, p2 = footprints.lookup("0805", "", 2)
    assert (p1.x_mm, p2.x_mm) == (-0.9125, 0.9125)
    assert (p1.width_mm, p1.height_mm, p1.drill_mm) == (1.025, 1.4, 0.0)


def test_soic8_numbering_is_counter_clockwise():
    pads = {p.number: p for p in footprints.lookup("SOIC-8", "", 8)}
    assert pads["1"].x_mm < 0 and pads["1"].y_mm < 0      # top-left
    assert pads["4"].x_mm < 0 and pads["4"].y_mm > 0      # bottom-left
    assert pads["5"].x_mm > 0 and pads["5"].y_mm > 0      # bottom-right
    assert pads["8"].x_mm > 0 and pads["8"].y_mm < 0      # top-right


# ── Generator ─────────────────────────────────────────────────────────

def test_generator_uses_smd_pads_for_0805():
    board = _board(ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2), x_mm=10, y_mm=10))
    pads = board.components[0].pads
    assert [round(p.x_mm, 4) for p in pads] == [9.0875, 10.9125]
    assert all(p.drill_mm == 0 for p in pads)


def test_generator_falls_back_to_generic_tht_for_unknown_package():
    board = _board(ComponentSpec(ref="X1", value="?", package="MYSTERY", pins=_pins(2), x_mm=10, y_mm=10))
    pads = board.components[0].pads
    assert [round(p.x_mm, 2) for p in pads] == [7.46, 12.54]
    assert all(p.drill_mm == 0.8 for p in pads)


def test_explicit_footprint_pads_win():
    fp = FootprintSpec(name="custom", pads=[
        PadSpec(number="1", x_mm=-2, width_mm=1, height_mm=2),
        PadSpec(number="2", x_mm=2, width_mm=1, height_mm=2),
    ])
    board = _board(ComponentSpec(ref="R1", value="1k", package="0805", footprint=fp,
                                 pins=_pins(2), x_mm=0, y_mm=0))
    assert [p.x_mm for p in board.components[0].pads] == [-2, 2]


def test_non_numeric_pins_map_by_order():
    pins = [PinSpec(number="A", name="A"), PinSpec(number="K", name="K")]
    board = _board(
        ComponentSpec(ref="D1", value="LED", package="LED_0805", pins=pins, x_mm=0, y_mm=0),
        ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2), x_mm=5, y_mm=0),
        nets=[NetSpec(name="N", connections=[PinRef(ref="D1", pin="K"), PinRef(ref="R1", pin="1")])],
    )
    d1 = {p.number: p for p in board.components[0].pads}
    assert set(d1) == {"A", "K"} and d1["K"].x_mm > d1["A"].x_mm
    assert d1["K"].net_name == "N"


def test_sot223_tab_is_extra_pad_on_pin_2():
    """The tab shares pin 2's number, so both pads must end up on pin 2's net."""
    board = _board(ComponentSpec(ref="U1", value="AMS1117", package="SOT-223", pins=_pins(3), x_mm=0, y_mm=0))
    numbers = [p.number for p in board.components[0].pads]
    assert numbers.count("2") == 2 and len(numbers) == 4


# ── Rotation ──────────────────────────────────────────────────────────

def test_rotation_90_is_counter_clockwise_and_swaps_extents():
    board = _board(ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2),
                                 x_mm=10, y_mm=10, rotation_deg=90))
    p1, p2 = board.components[0].pads
    # Local pad 1 at -X; after +90 (CCW as displayed, Y-down) it sits below the origin.
    assert p1.x_mm == pytest.approx(10) and p1.y_mm == pytest.approx(10.9125)
    assert p2.y_mm == pytest.approx(9.0875)
    assert p1.world_size() == pytest.approx((1.4, 1.025))


def test_kicad_export_writes_local_offsets_and_absolute_pad_angle(tmp_path):
    board = _board(ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2),
                                 x_mm=10, y_mm=10, rotation_deg=90))
    comp = board.components[0]
    assert pad_local_offset(comp, comp.pads[0]) == pytest.approx((-0.9125, 0.0))
    text = export_kicad_pcb(board, tmp_path / "b.kicad_pcb").read_text(encoding="utf-8")
    assert "(at 10 10 90)" in text
    assert re.search(r'\(pad "1" smd roundrect \(at -0\.9125 0 90\) \(size 1\.025 1\.4\)', text)
    assert "(roundrect_rratio 0.25)" in text


# ── Export / DRC / cost ───────────────────────────────────────────────

def test_gerber_has_paste_for_smd_and_rotated_apertures(tmp_path):
    board = _board(ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2),
                                 x_mm=10, y_mm=10, rotation_deg=90))
    export_gerber(board, tmp_path)
    assert (tmp_path / "F_Paste.gbr").exists()
    copper = (tmp_path / "F_Cu.gbr").read_text()
    assert "R,1.4000X1.0250" in copper   # rotated 90: board-axis width/height swapped
    assert not (tmp_path / "drill.drl").exists()  # all-SMD board has no holes


def test_fine_pitch_qfp_has_no_false_pad_clearance_errors():
    a = ComponentSpec(ref="U1", value="STM32", package="LQFP-48", footprint=None,
                      pins=_pins(48), x_mm=20, y_mm=20)
    board = _board(a)
    pads = board.components[0].pads
    left = sorted((p for p in pads if p.x_mm < 20 - 3), key=lambda p: p.y_mm)
    assert pad_edge_gap(left[0], left[1]) == pytest.approx(0.2)
    assert [v for v in DRCEngine(board).run_all() if v.rule == "pad_clearance"] == []


def test_cost_estimate_counts_smd_pads():
    r1 = ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2), x_mm=10, y_mm=10)
    board = _board(r1)
    est = estimate_cost(board, CircuitSpec(name="t", components=[r1], nets=[]), "jlcpcb", quantity=5)
    assert any("2 SMD pads" in n for n in est.notes)


def test_validation_notes_unknown_package():
    spec = CircuitSpec(name="t", components=[
        ComponentSpec(ref="X1", value="?", package="MYSTERY", pins=_pins(2)),
        ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2)),
    ], nets=[NetSpec(name="GND", connections=[PinRef(ref="X1", pin="1"), PinRef(ref="R1", pin="1")])])
    _, warnings = validate_circuit(spec)
    notes = [w.message for w in warnings if "pad geometry" in w.message]
    assert len(notes) == 1 and notes[0].startswith("X1:")


def test_sot223_tab_gets_pin_2s_net():
    from src.ai.schemas import NetSpec, PinRef
    board = _board(
        ComponentSpec(ref="U1", value="AMS1117", package="SOT-223", pins=_pins(3), x_mm=0, y_mm=0),
        ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2), x_mm=10, y_mm=0),
        nets=[NetSpec(name="VOUT", connections=[PinRef(ref="U1", pin="2"), PinRef(ref="R1", pin="1")])],
    )
    assert [p.net_name for p in board.components[0].pads if p.number == "2"] == ["VOUT", "VOUT"]
