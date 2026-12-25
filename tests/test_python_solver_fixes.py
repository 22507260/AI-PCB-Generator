"""Built-in solver: inductors in every analysis, Newton diodes, AC around the OP.

Reference values were cross-checked against ngspice 46.
"""

from __future__ import annotations

import numpy as np
import pytest

from src.simulation.python_solver import PythonSolver
from src.simulation.results import AnalysisConfig

D1N4148 = ".model D1N4148 D(IS=2.52e-9 RS=0.568 N=1.752 BV=100 IBV=100u)"
DLED = ".model DLED D(IS=1e-20 N=1.8 RS=5 BV=5)"


def _op(netlist):
    r = PythonSolver().solve(netlist, AnalysisConfig(analysis_type="op"))
    assert r.success, r.error_message
    return r.operating_point


# ── Inductors ─────────────────────────────────────────────────────────

def test_inductor_is_a_short_in_dc():
    op = _op("t\nV1 a 0 DC 5\nL1 a b 1m\nR1 b 0 1k\n.end")
    assert op.node_voltages["b"] == pytest.approx(5.0)
    assert op.branch_currents["L1"] == pytest.approx(5e-3)


def test_rl_transient_rises_with_time_constant():
    r = PythonSolver().solve("t\nV1 a 0 DC 5\nL1 a b 1m\nR1 b 0 1k\n.end",
                             AnalysisConfig(analysis_type="tran", tran_step=1e-8, tran_stop=5e-6))
    assert r.success, r.error_message
    vb = r.signals["v(b)"].values
    assert vb[0] == pytest.approx(0.0, abs=0.1)
    assert vb[100] == pytest.approx(5 * (1 - np.exp(-1)), abs=0.05)  # one tau = 1 µs
    assert vb[-1] == pytest.approx(5.0, abs=0.05)


def test_rlc_ac_peak_at_resonance():
    r = PythonSolver().solve(
        "t\nV1 a 0 DC 0 AC 1\nL1 a b 1m\nC1 b c 1u\nR1 c 0 10\n.end",
        AnalysisConfig(analysis_type="ac", ac_f_start=100, ac_f_stop=1e5, ac_n_points=10))
    assert r.success, r.error_message
    mag = r.signals["|v(c)|"].values
    assert len(r.x_axis.values) == 31            # 10 points per decade, like ngspice
    assert r.x_axis.values[int(np.argmax(mag))] == pytest.approx(5012, rel=0.01)
    assert max(mag) == pytest.approx(0.0, abs=0.01)


# ── Diodes ────────────────────────────────────────────────────────────

def test_reverse_biased_diode_blocks():
    op = _op(f"t\nV1 a 0 DC 5\nR1 a k 1k\nD1 0 k D1N4148\n{D1N4148}\n.end")
    assert op.node_voltages["k"] == pytest.approx(5.0, abs=1e-3)


def test_forward_diode_uses_its_model():
    op = _op(f"t\nV1 a 0 DC 5\nR1 a k 1k\nD1 k 0 D1N4148\n{D1N4148}\n.end")
    assert op.node_voltages["k"] == pytest.approx(0.6532, abs=0.002)   # ngspice 0.6532
    led = _op(f"t\nV1 a 0 DC 5\nR1 a k 330\nD1 k 0 DLED\n{DLED}\n.end")
    assert led.node_voltages["k"] == pytest.approx(1.9715, abs=0.005)   # ngspice 1.9715


def test_internal_series_resistance_node_is_hidden():
    op = _op(f"t\nV1 a 0 DC 5\nR1 a k 1k\nD1 k 0 D1N4148\n{D1N4148}\n.end")
    assert all("#" not in name for name in op.node_voltages)


def test_diode_in_transient_charges_capacitor_one_drop_below_supply():
    r = PythonSolver().solve(
        f"t\nV1 a 0 DC 5\nD1 a k D1N4148\nR1 k 0 1k\nC1 k 0 1u\n{D1N4148}\n.end",
        AnalysisConfig(analysis_type="tran", tran_step=1e-5, tran_stop=1e-2))
    assert r.success, r.error_message
    assert r.signals["v(k)"].values[-1] == pytest.approx(4.35, abs=0.05)


def test_diode_dc_sweep_shows_the_knee():
    r = PythonSolver().solve(
        f"t\nV1 a 0 DC 0\nR1 a k 1k\nD1 k 0 D1N4148\n{D1N4148}\n.end",
        AnalysisConfig(analysis_type="dc", dc_source="V1", dc_start=0, dc_stop=5, dc_step=1))
    vk = r.signals["v(k)"].values
    assert vk[0] == pytest.approx(0.0, abs=1e-6)
    assert all(b > a for a, b in zip(vk, vk[1:]))       # monotonic
    assert vk[-1] == pytest.approx(0.653, abs=0.01)


def test_forward_biased_diode_attenuates_ac():
    # Biased diode as the lower leg of a divider: small dynamic resistance
    r = PythonSolver().solve(
        f"t\nV1 a 0 DC 5 AC 1\nR1 a k 1k\nD1 k 0 D1N4148\n{D1N4148}\n.end",
        AnalysisConfig(analysis_type="ac", ac_f_start=1e3, ac_f_stop=1e3, ac_n_points=1,
                       ac_sweep_type="lin"))
    assert r.success, r.error_message
    assert r.signals["|v(k)|"].values[0] < -20     # well below the 0 dB input
