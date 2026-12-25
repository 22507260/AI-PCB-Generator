"""Specctra DSN/SES exchange with Freerouting (finding 18)."""

from __future__ import annotations

import shutil

import pytest

from src.ai.schemas import CircuitSpec, ComponentSpec, NetSpec, PinRef, PinSpec
from src.pcb.generator import PCBGenerator
from src.pcb.router import FreeroutingRouter
from src.pcb.rules import DRCEngine
from src.pcb.specctra import _parse_sexpr, export_dsn, import_ses, unconnected_pad_pairs
from src.vendor import find_freerouting_jar


def _pins(n):
    return [PinSpec(number=str(i + 1), name=str(i + 1)) for i in range(n)]


def _board():
    spec = CircuitSpec(name="t", components=[
        ComponentSpec(ref="R1", value="1k", package="0805", pins=_pins(2), x_mm=10, y_mm=10),
        ComponentSpec(ref="R2", value="1k", package="0805", pins=_pins(2), x_mm=30, y_mm=20),
        ComponentSpec(ref="U1", value="AMS1117-3.3", package="SOT-223", pins=_pins(3), x_mm=20, y_mm=30),
        ComponentSpec(ref="J1", value="hdr", package="PinHeader_1x02_P2.54mm", pins=_pins(2), x_mm=40, y_mm=10),
    ], nets=[
        NetSpec(name="N1", connections=[PinRef(ref="R1", pin="2"), PinRef(ref="R2", pin="1")]),
        NetSpec(name="GND", connections=[PinRef(ref="R1", pin="1"), PinRef(ref="U1", pin="1"),
                                         PinRef(ref="J1", pin="2")]),
        NetSpec(name="Net-(U1 out)", connections=[PinRef(ref="U1", pin="2"), PinRef(ref="R2", pin="2")]),
    ])
    return PCBGenerator(spec).generate()


# ── DSN export ────────────────────────────────────────────────────────

def test_dsn_is_well_formed_and_defines_everything_it_uses():
    dsn = export_dsn(_board())
    # The parser line holds a lone quote ("string_quote") that only Specctra readers understand
    tree = _parse_sexpr("\n".join(l for l in dsn.splitlines() if "string_quote" not in l))[0]
    assert tree[0] == "pcb"
    padstacks = {n[1] for n in tree if isinstance(n, list) and n[0] == "library"
                 for n in n[1:] if isinstance(n, list) and n[0] == "padstack"}
    used = {p[1] for p in _all(tree, "pin") if len(p) == 5}
    assert used and used <= padstacks                       # every pin's padstack is defined
    assert "(place R1 10000 -10000 front 0)" in dsn         # µm, Y up, side keyword
    assert "(resolution um 10)" in dsn and "(unit um)" in dsn


def test_dsn_keeps_duplicate_tab_pins_unique_and_quotes_odd_names():
    dsn = export_dsn(_board())
    assert '(pin Rect_2000x3800_T_um 2@1 ' in dsn            # SOT-223 tab, KiCad-style suffix
    assert "U1-2 U1-2@1" in dsn                              # both pads of pin 2 on its net
    assert '(net "Net-(U1 out)"' in dsn


def test_dsn_power_nets_get_their_own_width_class():
    dsn = export_dsn(_board())
    assert "(rule (width 500) (clearance 200))" in dsn      # GND is a power net: 0.5 mm
    assert "(rule (width 250) (clearance 200))" in dsn


def _all(node, key):
    if isinstance(node, list):
        if node and node[0] == key:
            yield node
        for child in node:
            yield from _all(child, key)


# ── SES import ────────────────────────────────────────────────────────

SES = """(session "b.ses"
  (base_design "b.dsn")
  (routes
    (resolution um 10)
    (network_out
      (net N1
        (wire (path F.Cu 2500 109125 -100000 200000 -100000 290875 -200000))
        (via "Via[0-1]_800:400_um" 200000 -100000)
      )
      (net "Net-(U1 out)"
        (wire (path B.Cu 2500 0 0 10000 0))
      )
    )
  )
)"""


def test_ses_import_scales_flips_and_keeps_nets():
    traces, vias = import_ses(SES, _board())
    n1 = [t for t in traces if t.net_name == "N1"]
    assert len(n1) == 2
    assert (n1[0].start_x, n1[0].start_y, n1[0].width_mm) == pytest.approx((10.9125, 10.0, 0.25))
    assert (n1[1].end_x, n1[1].end_y) == pytest.approx((29.0875, 20.0))
    assert [t.layer for t in traces if t.net_name == "Net-(U1 out)"] == ["B.Cu"]
    assert len(vias) == 1 and vias[0].net_name == "N1"
    assert (vias[0].x_mm, vias[0].y_mm) == pytest.approx((20.0, 10.0))


def test_unconnected_pairs_follow_the_copper():
    board = _board()
    board.traces, board.vias = import_ses(SES, board)
    pairs = unconnected_pad_pairs(board)
    nets = {a.net_name for a, _ in pairs}
    assert "N1" not in nets                       # routed pad to pad
    assert {"GND", "Net-(U1 out)"} <= nets        # nothing / a stray wire only


def test_empty_session_falls_back_instead_of_wiping_the_board(tmp_path, monkeypatch):
    board = _board()
    jar = tmp_path / "freerouting.jar"
    jar.write_text("x", encoding="utf-8")
    monkeypatch.setattr(FreeroutingRouter, "_java_available", lambda self: True)

    def fake_run(self, dsn, ses, timeout):
        ses.write_text('(session "b" (routes (resolution um 10) (network_out)))', encoding="utf-8")

    monkeypatch.setattr(FreeroutingRouter, "_run_freerouting", fake_run)
    routed = FreeroutingRouter(board, jar_path=str(jar)).route()
    assert any(not t.is_ratsnest for t in routed.traces)     # internal router took over


# ── Real Freerouting (skipped when Java or the JAR is missing) ────────

_jar = find_freerouting_jar()


@pytest.mark.skipif(not (_jar and shutil.which("java")), reason="Freerouting/Java not available")
def test_real_freerouting_routes_the_board():
    board = FreeroutingRouter(_board(), jar_path=_jar).route(timeout_seconds=300)
    copper = [t for t in board.traces if not t.is_ratsnest]
    assert copper and {t.net_name for t in copper} >= {"N1"}
    assert {t.width_mm for t in copper if t.net_name == "GND"} <= {0.5}
    errors = [v for v in DRCEngine(board).run_all()
              if v.severity == "error" and v.rule in ("trace_clearance", "trace_pad_clearance")]
    assert errors == []
