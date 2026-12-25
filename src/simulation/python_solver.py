"""Pure-Python MNA (Modified Nodal Analysis) SPICE solver.

Fallback when NgSpice is not installed. Supports R, C, L, independent voltage
sources and diodes in:
  - DC Operating Point and DC Sweep (Newton–Raphson for diodes)
  - Transient Analysis (Backward Euler for C/L, Newton per step)
  - AC Sweep (complex MNA, diodes linearised at the operating point)

Inductors and voltage sources carry a branch-current unknown; every node
has a tiny conductance to ground (gmin), as in SPICE, so floating nodes do
not make the system singular.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass

import numpy as np

from src.simulation.results import (
    AnalysisConfig,
    OperatingPoint,
    SimulationResult,
    WaveformData,
)

log = logging.getLogger(__name__)

_VT = 0.025852        # thermal voltage at 300 K
_GMIN = 1e-12         # conductance from every node to ground
_MAX_NEWTON = 150
_ABSTOL_V = 1e-6


# ---------------------------------------------------------------------------
# Netlist element dataclasses
# ---------------------------------------------------------------------------

@dataclass
class _Resistor:
    name: str
    n1: str
    n2: str
    value: float  # Ohms


@dataclass
class _Capacitor:
    name: str
    n1: str
    n2: str
    value: float  # Farads


@dataclass
class _Inductor:
    name: str
    n1: str
    n2: str
    value: float  # Henrys


@dataclass
class _VSource:
    name: str
    n_pos: str
    n_neg: str
    dc_value: float = 0.0
    ac_mag: float = 0.0
    ac_phase: float = 0.0


@dataclass
class _Diode:
    name: str
    n_anode: str
    n_cathode: str
    is_val: float = 1e-14
    n_factor: float = 1.0
    rs: float = 0.0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def _parse_netlist(netlist: str):
    """Parse a SPICE netlist string into element lists."""
    resistors: list[_Resistor] = []
    capacitors: list[_Capacitor] = []
    inductors: list[_Inductor] = []
    vsources: list[_VSource] = []
    diode_lines: list[list[str]] = []
    models: dict[str, dict] = {}

    for line in netlist.splitlines():
        line = line.strip()
        if not line or line.startswith("*") or line.startswith("."):
            if line.lower().startswith(".model"):
                _parse_model(line, models)
            continue

        parts = line.split()
        if len(parts) < 3:
            continue

        first = parts[0].upper()

        if first.startswith("R"):
            val = _parse_num(parts[3]) if len(parts) > 3 else 1e3
            resistors.append(_Resistor(parts[0], parts[1], parts[2], max(val, 1e-9)))

        elif first.startswith("C"):
            val = _parse_num(parts[3]) if len(parts) > 3 else 100e-9
            capacitors.append(_Capacitor(parts[0], parts[1], parts[2], max(val, 1e-15)))

        elif first.startswith("L"):
            val = _parse_num(parts[3]) if len(parts) > 3 else 1e-3
            inductors.append(_Inductor(parts[0], parts[1], parts[2], max(val, 1e-12)))

        elif first.startswith("V"):
            dc_val = 0.0
            ac_mag = 0.0
            ac_phase = 0.0
            for i, p in enumerate(parts[3:], 3):
                if p.upper() == "DC" and i + 1 < len(parts):
                    dc_val = _parse_num(parts[i + 1])
                elif p.upper() == "AC" and i + 1 < len(parts):
                    ac_mag = _parse_num(parts[i + 1])
                    if i + 2 < len(parts) and re.match(r"^[+-]?[\d.]", parts[i + 2]):
                        ac_phase = _parse_num(parts[i + 2])
                elif i == 3 and re.match(r"^[+-]?\d", p):
                    dc_val = _parse_num(p)
            vsources.append(_VSource(parts[0], parts[1], parts[2], dc_val, ac_mag, ac_phase))

        elif first.startswith("D"):
            diode_lines.append(parts)

    # Diodes are built after all .model lines are known
    diodes: list[_Diode] = []
    for parts in diode_lines:
        params = models.get(parts[3].upper(), {}) if len(parts) > 3 else {}
        diodes.append(_Diode(
            parts[0], parts[1], parts[2],
            is_val=params.get("IS", 1e-14),
            n_factor=params.get("N", 1.0),
            rs=params.get("RS", 0.0),
        ))

    return resistors, capacitors, inductors, vsources, diodes


def _parse_model(line: str, models: dict):
    """Parse a .model line (simplified)."""
    # .model NAME TYPE(params...)
    m = re.match(r"\.model\s+(\S+)\s+([A-Za-z]+)\s*\(([^)]*)\)", line, re.IGNORECASE)
    if m:
        name, mtype, params_str = m.groups()
        params = {}
        for key, value in re.findall(r"(\w+)\s*=\s*([\w.+-]+)", params_str):
            params[key.upper()] = _parse_num(value)
        models[name.upper()] = {"type": mtype.upper(), **params}


def _parse_num(s: str) -> float:
    """Parse a numeric string with optional SI suffix."""
    s = s.strip().rstrip(")")
    # Remove unit suffixes
    s = re.sub(r"[ΩFHVAWHz]+$", "", s, flags=re.IGNORECASE)

    suffixes = {
        "f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6,
        "m": 1e-3, "k": 1e3, "meg": 1e6, "g": 1e9, "t": 1e12,
    }
    lower = s.lower()
    for sfx, mult in sorted(suffixes.items(), key=lambda x: -len(x[0])):
        if lower.endswith(sfx):
            try:
                return float(s[:len(s) - len(sfx)]) * mult
            except ValueError:
                return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


# ---------------------------------------------------------------------------
# Diode equations
# ---------------------------------------------------------------------------

def _diode_iv(vd: float, d: _Diode) -> tuple[float, float]:
    """Junction current and conductance at voltage *vd* (exponent clamped)."""
    nvt = d.n_factor * _VT
    arg = vd / nvt
    if arg > 80.0:  # continue linearly past exp(80) to avoid overflow
        e = math.exp(80.0)
        current = d.is_val * (e * (1 + arg - 80.0) - 1)
        conductance = d.is_val * e / nvt
    else:
        e = math.exp(arg)
        current = d.is_val * (e - 1)
        conductance = d.is_val * e / nvt
    return current, conductance + _GMIN


def _pnjlim(v_new: float, v_old: float, d: _Diode) -> float:
    """SPICE junction-voltage limiting so Newton does not overshoot the exponential."""
    nvt = d.n_factor * _VT
    v_crit = nvt * math.log(nvt / (math.sqrt(2) * d.is_val))
    if v_new > v_crit and abs(v_new - v_old) > 2 * nvt:
        if v_old > 0:
            arg = 1 + (v_new - v_old) / nvt
            v_new = v_old + nvt * math.log(arg) if arg > 0 else v_crit
        else:
            v_new = nvt * math.log(v_new / nvt)
    return v_new


# ---------------------------------------------------------------------------
# Circuit assembly
# ---------------------------------------------------------------------------

class _Circuit:
    """Node/branch indexing and stamping shared by all analyses."""

    def __init__(self, R, C, L, V, D):
        self.R, self.C, self.L, self.V = list(R), list(C), list(L), list(V)
        self.D = list(D)

        # Diode series resistance gets its own resistor and internal node
        self.junctions: list[tuple[_Diode, str, str]] = []
        for d in self.D:
            if d.rs > 0:
                internal = f"{d.name}#int"
                self.R.append(_Resistor(f"{d.name}#rs", d.n_anode, internal, d.rs))
                self.junctions.append((d, internal, d.n_cathode))
            else:
                self.junctions.append((d, d.n_anode, d.n_cathode))

        nodes: set[str] = set()
        for e in (*self.R, *self.C, *self.L, *self.V):
            for attr in ("n1", "n2", "n_pos", "n_neg"):
                n = getattr(e, attr, None)
                if n and n != "0":
                    nodes.add(n)
        for _, a, k in self.junctions:
            nodes.update(n for n in (a, k) if n != "0")
        self.node_map = {n: i for i, n in enumerate(sorted(nodes))}
        self.n = len(self.node_map)
        self.v_row = {vs.name: self.n + k for k, vs in enumerate(self.V)}
        self.l_row = {l.name: self.n + len(self.V) + k for k, l in enumerate(self.L)}
        self.size = self.n + len(self.V) + len(self.L)

    def idx(self, node: str) -> int | None:
        return None if node == "0" else self.node_map.get(node)

    @staticmethod
    def _stamp_g(G, i1, i2, g) -> None:
        if i1 is not None:
            G[i1, i1] += g
        if i2 is not None:
            G[i2, i2] += g
        if i1 is not None and i2 is not None:
            G[i1, i2] -= g
            G[i2, i1] -= g

    def _stamp_branch(self, G, row, n_pos, n_neg) -> None:
        """Branch current flows from n_pos through the element to n_neg."""
        ip, im = self.idx(n_pos), self.idx(n_neg)
        if ip is not None:
            G[ip, row] += 1.0
            G[row, ip] += 1.0
        if im is not None:
            G[im, row] -= 1.0
            G[row, im] -= 1.0

    def _linear(self, mode: str, dt: float = 0.0, x_prev=None, omega: float = 0.0):
        """Matrix and RHS for everything except diode junctions."""
        dtype = complex if mode == "ac" else float
        G = np.zeros((self.size, self.size), dtype=dtype)
        s = np.zeros(self.size, dtype=dtype)
        for i in range(self.n):
            G[i, i] += _GMIN
        for r in self.R:
            self._stamp_g(G, self.idx(r.n1), self.idx(r.n2), 1.0 / r.value)
        for c in self.C:
            i1, i2 = self.idx(c.n1), self.idx(c.n2)
            if mode == "tran":
                geq = c.value / dt
                v_old = (x_prev[i1] if i1 is not None else 0.0) - (x_prev[i2] if i2 is not None else 0.0)
                self._stamp_g(G, i1, i2, geq)
                if i1 is not None:
                    s[i1] += geq * v_old
                if i2 is not None:
                    s[i2] -= geq * v_old
            elif mode == "ac":
                self._stamp_g(G, i1, i2, 1j * omega * c.value)
            # DC: open circuit
        for vs in self.V:
            row = self.v_row[vs.name]
            self._stamp_branch(G, row, vs.n_pos, vs.n_neg)
            if mode == "ac":
                s[row] = vs.ac_mag * complex(math.cos(math.radians(vs.ac_phase)),
                                             math.sin(math.radians(vs.ac_phase)))
            else:
                s[row] = vs.dc_value
        for l_elem in self.L:
            row = self.l_row[l_elem.name]
            self._stamp_branch(G, row, l_elem.n1, l_elem.n2)
            # Branch equation: V(n1) - V(n2) - Z * I = rhs
            if mode == "tran":
                G[row, row] -= l_elem.value / dt
                s[row] = -(l_elem.value / dt) * x_prev[row]
            elif mode == "ac":
                G[row, row] -= 1j * omega * l_elem.value
            # DC: short circuit (V1 - V2 = 0)
        return G, s

    def _junction_voltage(self, x, a: str, k: str) -> float:
        ia, ik = self.idx(a), self.idx(k)
        return (x[ia] if ia is not None else 0.0) - (x[ik] if ik is not None else 0.0)

    def solve_nonlinear(self, mode: str, x0, dt: float = 0.0, x_prev=None):
        """Newton–Raphson solve for DC or one transient step; returns x or None."""
        G_lin, s_lin = self._linear(mode, dt, x_prev)
        x = np.array(x0, dtype=float)
        if not self.junctions:
            return np.linalg.solve(G_lin, s_lin)

        vd = [self._junction_voltage(x, a, k) for _, a, k in self.junctions]
        for _ in range(_MAX_NEWTON):
            G, s = G_lin.copy(), s_lin.copy()
            for (d, a, k), v in zip(self.junctions, vd):
                current, gd = _diode_iv(v, d)
                ieq = current - gd * v
                ia, ik = self.idx(a), self.idx(k)
                self._stamp_g(G, ia, ik, gd)
                if ia is not None:
                    s[ia] -= ieq
                if ik is not None:
                    s[ik] += ieq
            x_new = np.linalg.solve(G, s)
            converged = np.max(np.abs(x_new[: self.n] - x[: self.n]), initial=0.0) < _ABSTOL_V
            x = x_new
            new_vd = [
                _pnjlim(self._junction_voltage(x, a, k), v_old, d)
                for (d, a, k), v_old in zip(self.junctions, vd)
            ]
            limited = any(abs(n - self._junction_voltage(x, a, k)) > 1e-12
                          for n, (_, a, k) in zip(new_vd, self.junctions))
            vd = new_vd
            if converged and not limited:
                return x
        return None

    def small_signal_g(self, x_op) -> list[tuple[str, str, float]]:
        """Diode junction conductances at the operating point, for AC."""
        return [(a, k, _diode_iv(self._junction_voltage(x_op, a, k), d)[1])
                for d, a, k in self.junctions]


# ---------------------------------------------------------------------------
# MNA solver
# ---------------------------------------------------------------------------

class PythonSolver:
    """Pure-Python MNA circuit solver."""

    def solve(self, netlist: str, config: AnalysisConfig) -> SimulationResult:
        """Run simulation on a SPICE netlist string."""
        try:
            resistors, capacitors, inductors, vsources, diodes = _parse_netlist(netlist)

            if config.analysis_type == "op":
                return self._solve_dc_op(resistors, capacitors, inductors, vsources, diodes)
            elif config.analysis_type == "tran":
                return self._solve_tran(resistors, capacitors, inductors, vsources, diodes, config)
            elif config.analysis_type == "dc":
                return self._solve_dc_sweep(resistors, capacitors, inductors, vsources, diodes, config)
            elif config.analysis_type == "ac":
                return self._solve_ac(resistors, capacitors, inductors, vsources, diodes, config)
            else:
                return SimulationResult(
                    analysis_type=config.analysis_type,
                    success=False,
                    error_message=f"Unknown analysis type: {config.analysis_type}",
                    engine_used="built-in",
                )
        except Exception as e:
            log.exception("Python solver error")
            return SimulationResult(
                analysis_type=config.analysis_type,
                success=False,
                error_message=str(e),
                engine_used="built-in",
            )

    @staticmethod
    def _fail(analysis: str, message: str) -> SimulationResult:
        return SimulationResult(analysis_type=analysis, success=False,
                                error_message=message, engine_used="built-in")

    @staticmethod
    def _visible_nodes(ckt: _Circuit) -> dict[str, int]:
        """Node map without internal nodes (diode series-resistance nodes)."""
        return {n: i for n, i in ckt.node_map.items() if "#" not in n}

    # ----- DC Operating Point -----

    def _dc_solution(self, ckt: _Circuit, x0=None):
        x0 = np.zeros(ckt.size) if x0 is None else x0
        return ckt.solve_nonlinear("dc", x0)

    def _solve_dc_op(self, R, C, L, V, D) -> SimulationResult:
        ckt = _Circuit(R, C, L, V, D)
        if ckt.n == 0:
            return self._fail("op", "No nodes found in circuit")
        try:
            x = self._dc_solution(ckt)
        except np.linalg.LinAlgError:
            x = None
        if x is None:
            return self._fail("op", "DC operating point did not converge")

        op = OperatingPoint()
        for name, idx in self._visible_nodes(ckt).items():
            op.node_voltages[name] = float(x[idx])
        for vs in ckt.V:
            op.branch_currents[vs.name] = float(x[ckt.v_row[vs.name]])
        for l_elem in ckt.L:
            op.branch_currents[l_elem.name] = float(x[ckt.l_row[l_elem.name]])
        return SimulationResult(
            analysis_type="op", success=True,
            operating_point=op, engine_used="built-in",
        )

    # ----- Transient Analysis -----

    def _solve_tran(self, R, C, L, V, D, config: AnalysisConfig) -> SimulationResult:
        ckt = _Circuit(R, C, L, V, D)
        if ckt.n == 0:
            return self._fail("tran", "No nodes found")

        dt = config.tran_step
        t_stop = config.tran_stop
        t_start = config.tran_start
        n_steps = int((t_stop - t_start) / dt) + 1
        if n_steps > 50000:  # limit to a reasonable number of points
            dt = (t_stop - t_start) / 50000
            n_steps = 50001
        times = np.linspace(t_start, t_stop, n_steps)

        visible = self._visible_nodes(ckt)
        history: dict[str, list[float]] = {name: [] for name in visible}

        # Start from rest (capacitors discharged, no inductor current)
        x_prev = np.zeros(ckt.size)
        for _ in range(n_steps):
            try:
                x = ckt.solve_nonlinear("tran", x_prev, dt=dt, x_prev=x_prev)
            except np.linalg.LinAlgError:
                x = None
            if x is None:
                return self._fail("tran", "Transient step did not converge")
            for name, idx in visible.items():
                history[name].append(float(x[idx]))
            x_prev = x

        x_axis = WaveformData(name="time", unit="s", values=times)
        signals = {
            f"v({name})": WaveformData(name=f"v({name})", unit="V", values=np.array(vals))
            for name, vals in history.items()
        }
        return SimulationResult(
            analysis_type="tran", success=True,
            x_axis=x_axis, signals=signals, engine_used="built-in",
        )

    # ----- DC Sweep -----

    def _solve_dc_sweep(self, R, C, L, V, D, config: AnalysisConfig) -> SimulationResult:
        src_name = config.dc_source.upper()
        src = next((vs for vs in V if vs.name.upper() == src_name), None)
        if src is None:
            return self._fail("dc", f"Source '{config.dc_source}' not found")

        ckt = _Circuit(R, C, L, V, D)
        sweep_vals = np.arange(config.dc_start, config.dc_stop + config.dc_step / 2, config.dc_step)
        visible = self._visible_nodes(ckt)
        history: dict[str, list[float]] = {name: [] for name in visible}

        x = np.zeros(ckt.size)
        original = src.dc_value
        try:
            for sv in sweep_vals:
                src.dc_value = sv
                try:
                    solved = self._dc_solution(ckt, x)  # continue from the previous point
                except np.linalg.LinAlgError:
                    solved = None
                if solved is None:
                    return self._fail("dc", f"DC sweep did not converge at {sv:g} V")
                x = solved
                for name, idx in visible.items():
                    history[name].append(float(x[idx]))
        finally:
            src.dc_value = original

        x_axis = WaveformData(name=config.dc_source, unit="V", values=sweep_vals)
        signals = {
            f"v({name})": WaveformData(name=f"v({name})", unit="V", values=np.array(vals))
            for name, vals in history.items()
        }
        return SimulationResult(
            analysis_type="dc", success=True,
            x_axis=x_axis, signals=signals, engine_used="built-in",
        )

    # ----- AC Analysis -----

    def _solve_ac(self, R, C, L, V, D, config: AnalysisConfig) -> SimulationResult:
        """AC small-signal analysis around the DC operating point."""
        ckt = _Circuit(R, C, L, V, D)
        if ckt.n == 0:
            return self._fail("ac", "No nodes found")

        try:
            x_op = self._dc_solution(ckt)
        except np.linalg.LinAlgError:
            x_op = None
        if x_op is None:
            return self._fail("ac", "DC operating point did not converge")
        junction_g = ckt.small_signal_g(x_op)

        if config.ac_sweep_type == "lin":
            freqs = np.linspace(config.ac_f_start, config.ac_f_stop, config.ac_n_points)
        elif config.ac_sweep_type == "oct":
            n_oct = math.log2(config.ac_f_stop / config.ac_f_start)
            freqs = np.geomspace(config.ac_f_start, config.ac_f_stop,
                                 int(n_oct * config.ac_n_points) + 1)
        else:  # dec: n points per decade
            n_dec = math.log10(config.ac_f_stop / config.ac_f_start)
            freqs = np.geomspace(config.ac_f_start, config.ac_f_stop,
                                 max(2, int(round(n_dec * config.ac_n_points)) + 1))

        visible = self._visible_nodes(ckt)
        history_mag: dict[str, list[float]] = {name: [] for name in visible}
        history_phase: dict[str, list[float]] = {name: [] for name in visible}

        for freq in freqs:
            G, s = ckt._linear("ac", omega=2.0 * math.pi * freq)
            for a, k, g in junction_g:
                ckt._stamp_g(G, ckt.idx(a), ckt.idx(k), g)
            x = np.linalg.solve(G, s)
            for name, idx in visible.items():
                v = x[idx]
                history_mag[name].append(20 * math.log10(abs(v)) if abs(v) > 1e-15 else -300.0)
                history_phase[name].append(math.degrees(math.atan2(v.imag, v.real)))

        x_axis = WaveformData(name="frequency", unit="Hz", values=freqs)
        signals: dict[str, WaveformData] = {}
        for name in visible:
            signals[f"|v({name})|"] = WaveformData(
                name=f"|v({name})|", unit="dB", values=np.array(history_mag[name]),
            )
            signals[f"∠v({name})"] = WaveformData(
                name=f"∠v({name})", unit="°", values=np.array(history_phase[name]),
            )
        return SimulationResult(
            analysis_type="ac", success=True,
            x_axis=x_axis, signals=signals, engine_used="built-in",
        )
