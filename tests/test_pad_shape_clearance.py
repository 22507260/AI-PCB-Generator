"""Trace-to-pad clearance uses each pad's real shape (rounded corners, rotation)."""

from __future__ import annotations

import math

import pytest

from src.pcb.generator import Board, Pad, PlacedComponent, TraceSegment
from src.pcb.rules import DRCEngine


def _dist(pad, x1, y1, x2, y2):
    return DRCEngine._segment_pad_distance(
        TraceSegment(net_name="A", start_x=x1, start_y=y1, end_x=x2, end_y=y2), pad)


def test_oval_pad_corner_is_not_square():
    # Case from the KiCadRoutingTools spike: TO-220 oval pad and a diagonal 0.5 mm trace.
    pad = Pad(x_mm=18.942, y_mm=11.25, width_mm=1.905, height_mm=2.0, shape="oval")
    edge = _dist(pad, 17.0, 11.0, 18.3, 9.7) - 0.25
    assert edge > 0.15                                     # was -0.081 with a square box
    pad_rect = Pad(x_mm=18.942, y_mm=11.25, width_mm=1.905, height_mm=2.0, shape="rect")
    assert _dist(pad_rect, 17.0, 11.0, 18.3, 9.7) - 0.25 < 0     # a real rectangle is hit


def test_roundrect_corner_radius_is_a_quarter_of_the_short_side():
    pad = Pad(x_mm=0, y_mm=0, width_mm=1.0, height_mm=1.4, shape="roundrect")   # r = 0.25
    # Point diagonally off the corner: distance to the rounded corner, not the square one
    cx, cy = 0.5 - 0.25, 0.7 - 0.25                       # corner circle centre
    d = 0.3
    px, py = cx + (0.25 + d) / math.sqrt(2), cy + (0.25 + d) / math.sqrt(2)
    assert _dist(pad, px, py, px + 1, py + 1) == pytest.approx(d, abs=1e-9)


def test_straight_sides_unchanged():
    pad = Pad(x_mm=0, y_mm=0, width_mm=2.0, height_mm=0.4, shape="roundrect")
    assert _dist(pad, -5, 0.825, 5, 0.825) == pytest.approx(0.625)


def test_circle_pad():
    pad = Pad(x_mm=0, y_mm=0, width_mm=1.6, height_mm=1.6, shape="circle")
    assert _dist(pad, -5, 2.0, 5, 2.0) == pytest.approx(1.2)


def test_rotated_pad_uses_its_own_frame():
    # 2.0 x 0.4 mm pad rotated 90°: its long side now runs along Y
    pad = Pad(x_mm=0, y_mm=0, width_mm=2.0, height_mm=0.4, shape="rect", rotation_deg=90)
    assert _dist(pad, 0.5, -5, 0.5, 5) == pytest.approx(0.3)     # passes beside the long side
    assert _dist(pad, -5, 1.2, 5, 1.2) == pytest.approx(0.2)     # beyond the end


def test_trace_through_pad_is_zero():
    pad = Pad(x_mm=0, y_mm=0, width_mm=1.0, height_mm=1.0, shape="oval")
    assert _dist(pad, -2, 0, 2, 0) == 0.0


def test_drc_no_longer_flags_trace_near_oval_corner():
    pad = Pad(number="2", component_ref="U1", x_mm=18.942, y_mm=11.25, width_mm=1.905,
              height_mm=2.0, shape="oval", drill_mm=1.1, net_name="GND")
    board = Board(components=[PlacedComponent(ref="U1", pads=[pad])], traces=[
        TraceSegment(net_name="VIN", start_x=17.0, start_y=11.0, end_x=18.3, end_y=9.7, width_mm=0.5)])
    assert [v for v in DRCEngine(board).run_all() if v.rule == "trace_pad_clearance"] == []
