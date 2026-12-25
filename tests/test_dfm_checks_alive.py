"""DFM checks that could never fire or always fired (finding 19)."""

from __future__ import annotations

from src.pcb.dfm import DFMEngine
from src.pcb.generator import Board, BoardOutline, Pad, PlacedComponent, TraceSegment
from src.pcb.rules import DRCEngine


def _r(ref, x, y, net1="", net2="", layer="F.Cu"):
    return PlacedComponent(ref=ref, x_mm=x, y_mm=y, layer=layer, pads=[
        Pad(number="1", component_ref=ref, x_mm=x - 0.9, y_mm=y, width_mm=1.0, height_mm=1.4,
            shape="roundrect", net_name=net1),
        Pad(number="2", component_ref=ref, x_mm=x + 0.9, y_mm=y, width_mm=1.0, height_mm=1.4,
            shape="roundrect", net_name=net2),
    ])


def _board(*comps, traces=()):
    return Board(outline=BoardOutline(width_mm=40, height_mm=40), components=list(comps),
                 traces=list(traces))


# ── DFM-005 ───────────────────────────────────────────────────────────

def test_silkscreen_crossing_a_neighbours_pad_is_reported():
    # R2 sits so that R1's silk outline (0.5 mm around its pads) runs over R2's pad 1
    issues = DFMEngine(_board(_r("R1", 10, 10), _r("R2", 13.2, 10)))._check_silkscreen_over_pads()
    assert {tuple(i.refs) for i in issues} >= {("R1", "R2")}


def test_well_spaced_parts_have_no_silkscreen_issue():
    assert DFMEngine(_board(_r("R1", 10, 10), _r("R2", 20, 10)))._check_silkscreen_over_pads() == []


def test_back_side_smd_pads_are_not_under_front_silkscreen():
    board = _board(_r("R1", 10, 10), _r("R2", 13.2, 10, layer="B.Cu"))
    assert [i for i in DFMEngine(board)._check_silkscreen_over_pads() if "R2:" in i.description] == []


# ── DFM-009 ───────────────────────────────────────────────────────────

def test_normal_one_sided_board_is_not_flagged():
    comps = [_r(f"R{i}", 5 + 3 * (i % 10), 5 + 4 * (i // 10)) for i in range(30)]
    traces = [TraceSegment(net_name="N", start_x=2, start_y=y, end_x=38, end_y=y) for y in range(2, 38, 4)]
    assert DFMEngine(_board(*comps, traces=traces))._check_copper_balance() == []


def test_large_one_sided_copper_is_flagged():
    pour = [TraceSegment(net_name="GND", start_x=0, start_y=y, end_x=40, end_y=y, width_mm=1.0)
            for y in range(0, 40)]       # ~100% of F.Cu
    issues = DFMEngine(_board(traces=pour))._check_copper_balance()
    assert len(issues) == 1 and issues[0].code == "DFM-009"


# ── Unrouted boards ───────────────────────────────────────────────────

def _unrouted():
    guide = TraceSegment(net_name="N", start_x=10.9, start_y=10, end_x=19.1, end_y=10, is_ratsnest=True)
    return _board(_r("R1", 10, 10, net2="N"), _r("R2", 20, 10, net1="N"), traces=[guide])


def test_dfm_says_when_the_board_is_not_routed():
    issues = DFMEngine(_unrouted()).run_all()
    note = [i for i in issues if i.code == "DFM-000"]
    assert len(note) == 1 and "1 of 1 nets" in note[0].description


def test_drc_says_when_the_board_is_not_routed():
    violations = [v for v in DRCEngine(_unrouted()).run_all() if v.rule == "unrouted"]
    assert len(violations) == 1 and violations[0].severity == "warning"


def test_routed_board_has_no_unrouted_note():
    board = _unrouted()
    board.traces[0].is_ratsnest = False
    assert not [i for i in DFMEngine(board).run_all() if i.code == "DFM-000"]
    assert not [v for v in DRCEngine(board).run_all() if v.rule == "unrouted"]
