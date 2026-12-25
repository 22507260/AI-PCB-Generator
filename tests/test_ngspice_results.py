"""NgSpice result parsing: operating point, AC in dB, sweeps, name case."""

from __future__ import annotations

import struct

import numpy as np
import pytest

from src.simulation.engine import NgSpiceEngine, _restore_node_case
from src.simulation.result_parser import parse_raw_file
from src.simulation.results import AnalysisConfig, OperatingPoint, SimulationResult


def _write_raw(path, plotname, variables, rows, complex_=False):
    header = [
        "Title: test", "Date: x", f"Plotname: {plotname}",
        f"Flags: {'complex' if complex_ else 'real'}",
        f"No. Variables: {len(variables)}", f"No. Points: {len(rows)}", "Variables:",
    ]
    header += [f"\t{i}\t{name}\t{kind}" for i, (name, kind) in enumerate(variables)]
    header.append("Binary:")
    data = b""
    for row in rows:
        for value in row:
            data += struct.pack("<dd", value.real, value.imag) if complex_ else struct.pack("<d", value)
    path.write_bytes(("\n".join(header) + "\n").encode() + data)
    return str(path)


def test_operating_point_fills_table(tmp_path):
    path = _write_raw(tmp_path / "op.raw", "Operating Point",
                      [("v(a)", "voltage"), ("v(b)", "voltage"), ("i(v1)", "current")],
                      [[5.0, 2.5, -0.0025]])
    r = parse_raw_file(path, AnalysisConfig(analysis_type="op"))
    assert r.success and r.x_axis is None
    assert r.operating_point.node_voltages == {"a": 5.0, "b": 2.5}
    assert r.operating_point.branch_currents == {"v1": -0.0025}


def test_ac_is_db_and_frequency_is_not_a_signal(tmp_path):
    path = _write_raw(tmp_path / "ac.raw", "AC Analysis",
                      [("frequency", "frequency"), ("v(out)", "voltage")],
                      [[10 + 0j, 1 + 0j], [1000 + 0j, 0.5 + 0.5j]], complex_=True)
    r = parse_raw_file(path, AnalysisConfig(analysis_type="ac"))
    assert list(r.x_axis.values) == [10, 1000]
    assert set(r.signals) == {"|v(out)|", "∠v(out)"}
    mag = r.signals["|v(out)|"]
    assert mag.unit == "dB"
    assert mag.values == pytest.approx([0.0, 20 * np.log10(np.sqrt(0.5))])
    assert r.signals["∠v(out)"].values == pytest.approx([0.0, 45.0])


def test_dc_sweep_x_axis_is_the_swept_source(tmp_path):
    path = _write_raw(tmp_path / "dc.raw", "DC transfer characteristic",
                      [("v-sweep", "voltage"), ("v(out)", "voltage")], [[0.0, 0.0], [1.0, 0.5]])
    r = parse_raw_file(path, AnalysisConfig(analysis_type="dc", dc_source="Vauto_1"))
    assert r.x_axis.name == "Vauto_1" and list(r.signals) == ["v(out)"]


def test_restore_node_case():
    result = SimulationResult(analysis_type="op", operating_point=OperatingPoint(
        node_voltages={"vout": 5.0, "12v": 12.0}, branch_currents={"vauto_1": 0.1}))
    _restore_node_case(result, "Vauto_1 VOUT 0 DC 5\nR1 12V VOUT 1k")
    assert result.operating_point.node_voltages == {"VOUT": 5.0, "12V": 12.0}
    assert result.operating_point.branch_currents == {"Vauto_1": 0.1}


# ── Real ngspice (skipped when it is not installed) ───────────────────

_engine = NgSpiceEngine()
needs_ngspice = pytest.mark.skipif(not _engine.find_ngspice(), reason="ngspice not installed")

_DIVIDER = "t\nV1 VCC 0 DC 5\nR1 VCC MID 1k\nR2 MID 0 1k\n.op\n.end"


@needs_ngspice
def test_ngspice_operating_point():
    r = _engine.run(_DIVIDER, AnalysisConfig(analysis_type="op"))
    assert r.success and r.operating_point is not None
    assert r.operating_point.node_voltages["MID"] == pytest.approx(2.5)
    assert r.operating_point.node_voltages["VCC"] == pytest.approx(5.0)


@needs_ngspice
def test_ngspice_ac_rc_corner():
    net = ("t\nV1 IN 0 DC 0 AC 1\nR1 IN OUT 1k\nC1 OUT 0 159.15n\n"
           ".ac dec 1 10 100k\n.end")
    r = _engine.run(net, AnalysisConfig(analysis_type="ac"))
    mag = dict(zip(np.round(r.x_axis.values), r.signals["|v(OUT)|"].values))
    assert mag[1000] == pytest.approx(-3.01, abs=0.05)
    assert mag[10000] == pytest.approx(-20.0, abs=0.1)
