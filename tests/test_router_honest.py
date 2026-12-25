"""The internal router must route around obstacles or leave connections unrouted,
never draw copper through other nets; DRC must catch trace-to-trace clearance."""

from __future__ import annotations

import pytest

from src.ai.schemas import CircuitSpec, ComponentSpec, NetSpec, PinRef, PinSpec
from src.pcb.exporter import export_gerber, export_kicad_pcb
from src.pcb.generator import (
    Board,
    BoardOutline,
    Pad,
    PCBGenerator,
    PlacedComponent,
    TraceSegment,
)
from src.pcb.router import _maze_route
from src.pcb.rules import DRCEngine


def _pins(n=2):
    return [PinSpec(number=str(i + 1), name=str(i + 1)) for i in range(n)]


def _r(ref, x, y, **kw):
    return ComponentSpec(ref=ref, value="1k", package="0805", pins=_pins(), x_mm=x, y_mm=y, **kw)


def _route(spec):
    return _maze_route(PCBGenerator(spec).generate())


def _violations(board, rule):
    return [v for v in DRCEngine(board).run_all() if v.rule == rule]


def test_routes_around_a_part_in_the_way():
    spec = CircuitSpec(name="t", components=[_r("R1", 10, 20), _r("R2", 40, 20), _r("R3", 25, 20)],
                       nets=[NetSpec(name="N", connections=[PinRef(ref="R1", pin="2"),
                                                            PinRef(ref="R2", pin="1")])])
    board = _route(spec)
    copper = [t for t in board.traces if not t.is_ratsnest]
    assert copper and len(copper) > 1          # a detour, not one straight segment
    assert not [t for t in board.traces if t.is_ratsnest]
    assert _violations(board, "trace_pad_clearance") == []
    # Ends exactly on the pad centres
    r1p2 = board.components[0].pads[1]
    assert (copper[0].start_x, copper[0].start_y) == pytest.approx((r1p2.x_mm, r1p2.y_mm))


def test_power_net_keeps_its_width():
    spec = CircuitSpec(name="t", components=[_r("R1", 10, 10), _r("R2", 30, 10)],
                       nets=[NetSpec(name="VCC", connections=[PinRef(ref="R1", pin="2"),
                                                              PinRef(ref="R2", pin="1")])])
    board = _route(spec)
    assert {t.width_mm for t in board.traces} == {0.5}


def test_crossing_nets_do_not_overlap():
    # N1 runs left-right, N2 top-bottom across it: on one layer one of them must
    # detour or stay unrouted; there must be no copper crossing.
    spec = CircuitSpec(name="t", components=[
        _r("R1", 5, 20), _r("R2", 45, 20), _r("R3", 25, 5, rotation_deg=90), _r("R4", 25, 35, rotation_deg=90)],
        nets=[NetSpec(name="N1", connections=[PinRef(ref="R1", pin="2"), PinRef(ref="R2", pin="1")]),
              NetSpec(name="N2", connections=[PinRef(ref="R3", pin="1"), PinRef(ref="R4", pin="2")])])
    board = _route(spec)
    assert _violations(board, "trace_clearance") == []
    assert _violations(board, "trace_pad_clearance") == []


def _boxed_in_board():
    """Pad P (net A) surrounded by a ring of unconnected pads; its partner is outside."""
    ring = [Pad(number=str(i), x_mm=20 + dx, y_mm=20 + dy, width_mm=1.5, height_mm=1.5, shape="rect")
            for i, (dx, dy) in enumerate([(-1.5, -1.5), (0, -1.5), (1.5, -1.5), (-1.5, 0),
                                          (1.5, 0), (-1.5, 1.5), (0, 1.5), (1.5, 1.5)])]
    for p in ring:
        p.component_ref = "X"
    inner = Pad(number="1", x_mm=20, y_mm=20, width_mm=0.6, height_mm=0.6, shape="rect",
                net_name="A", component_ref="U1")
    outer = Pad(number="1", x_mm=5, y_mm=5, width_mm=1, height_mm=1, shape="rect",
                net_name="A", component_ref="U2")
    return Board(
        outline=BoardOutline(x_mm=0, y_mm=0, width_mm=40, height_mm=40),
        components=[PlacedComponent(ref="X", pads=ring), PlacedComponent(ref="U1", pads=[inner]),
                    PlacedComponent(ref="U2", pads=[outer])],
    )


def test_unroutable_connection_is_left_as_guide_not_copper(tmp_path):
    board = _maze_route(_boxed_in_board())
    assert board.traces and all(t.is_ratsnest for t in board.traces)
    export_gerber(board, tmp_path)
    assert "D01*" not in (tmp_path / "F_Cu.gbr").read_text()
    kicad = export_kicad_pcb(board, tmp_path / "b.kicad_pcb").read_text(encoding="utf-8")
    assert "(segment" not in kicad


def test_drc_reports_crossing_traces():
    board = Board(traces=[TraceSegment(net_name="A", start_x=0, start_y=0, end_x=10, end_y=10),
                          TraceSegment(net_name="B", start_x=0, start_y=10, end_x=10, end_y=0)])
    assert len(_violations(board, "trace_clearance")) == 1


def test_drc_ignores_other_layer_and_same_net_traces():
    board = Board(traces=[
        TraceSegment(net_name="A", start_x=0, start_y=0, end_x=10, end_y=0, layer="F.Cu"),
        TraceSegment(net_name="B", start_x=0, start_y=0.1, end_x=10, end_y=0.1, layer="B.Cu"),
        TraceSegment(net_name="A", start_x=0, start_y=0.1, end_x=10, end_y=0.1, layer="F.Cu"),
    ])
    assert _violations(board, "trace_clearance") == []


def test_drc_trace_to_rect_pad_uses_pad_box():
    # A trace passing 0.5 mm from the long side of a 2 x 0.4 mm pad is fine,
    # although a circle of the pad's width (2 mm) would overlap it.
    pad = Pad(number="1", x_mm=0, y_mm=0, width_mm=2.0, height_mm=0.4, shape="rect",
              net_name="B", component_ref="U1")
    board = Board(components=[PlacedComponent(ref="U1", pads=[pad])],
                  traces=[TraceSegment(net_name="A", start_x=-5, start_y=0.825, end_x=5, end_y=0.825)])
    assert _violations(board, "trace_pad_clearance") == []
